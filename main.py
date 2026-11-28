"""astrbot_plugin_st_preset — 让 AstrBot 兼容 SillyTavern(酒馆) 预设。

- 导入酒馆 Chat Completion 预设 JSON（prompts/prompt_order/正则脚本/采样参数）
- 按酒馆语义拼装提示词：宏引擎(setvar/getvar/random/...)、标记展开、
  @D 深度注入、正则脚本（含 <interactive_input> 包裹、历史摘要压缩等）
- 只影响展示不污染历史：思维链/HTML 面板清洗后发送，原始输出进历史
- 与其他插件共存：钩子最后执行（负 priority），默认保留已有 system_prompt

指令：/preset (别名: /tavern, /预设)
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Dict, Optional, Set

from astrbot.api import logger, AstrBotConfig
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.message_components import File
from astrbot.api.star import Context, Star, StarTools
from astrbot.api.provider import LLMResponse, ProviderRequest

from .core.compiler import BuildOptions, PromptBuilder, RoleplayContext, compile_preset, parse_preset_json
from .core.cleaner import clean_for_display
from .core.guard import should_bypass
from .core.preset import STPreset
from .core.store import PluginData, extract_card_from_json, safe_name

PLUGIN_NAME = "astrbot_plugin_st_preset"

# 已知会争夺 OnLLMRequestEvent 提示词控制权的插件（仅提醒，不阻止）
CONFLICT_PLUGIN_HINTS = (
    "astrbot_plugin_tavern_preset",   # 同类演示插件（不带 _plus 后缀）
    "astrbot_plugin_komeiji_tavern",
    "astrbot_plugin_tavern",
)

COMMAND_ALIASES = ("preset", "tavern", "stpreset", "预设", "酒馆预设")


class TavernPresetPlusPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.data: Optional[PluginData] = None
        self._preset_cache: Dict[str, STPreset] = {}
        self._preset_cache_src: Dict[str, str] = {}
        self._capture: Dict[str, dict] = {}  # umo -> {"kind","ts"}
        self._debug_sessions: Set[str] = set()

    # ==================================================================
    # 生命周期
    # ==================================================================
    async def initialize(self):
        data_dir = str(StarTools.get_data_dir(PLUGIN_NAME))
        builtin_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "presets")
        self.data = PluginData(data_dir, builtin_presets_dir=builtin_dir)
        logger.info(f"[{PLUGIN_NAME}] 数据目录: {data_dir} | 内置预设: {builtin_dir}")
        try:
            from .core.regexes import USING_REGEX_MODULE
            if not USING_REGEX_MODULE:
                logger.warning(
                    f"[{PLUGIN_NAME}] 未安装 regex 模块，部分酒馆正则脚本"
                    "（含变长断言，如 Kemini 历史摘要压缩）将无法生效。"
                    "请安装: pip install regex"
                )
        except Exception:
            pass
        try:
            from astrbot.core.star.star_map import star_map

            loaded = {getattr(p, "name", "") for p in star_map.values() if p is not None}
            hints = {h for h in CONFLICT_PLUGIN_HINTS if h in loaded}
            if hints:
                logger.warning(
                    f"[{PLUGIN_NAME}] 检测到可能冲突的插件: {', '.join(hints)}。"
                    "这些插件同样会改写 LLM 提示词，建议只保留一个，避免互相覆盖。"
                )
        except Exception:
            pass

    async def terminate(self):
        self._preset_cache.clear()
        self._capture.clear()

    # ==================================================================
    # 内部工具
    # ==================================================================
    def _preset_for_session(self, umo: str) -> Optional[STPreset]:
        if self.data.get_binding(umo) == "__off__":
            return None
        name = self.data.get_binding(umo)
        if not name:
            name = (self.config.get("default_preset") or "").strip()
        if not name:
            return None
        return self._load_preset(name)

    def _load_preset(self, name: str) -> Optional[STPreset]:
        name = safe_name(name)
        raw = self.data.load_preset_raw(name)
        if raw is None:
            return None
        cached = self._preset_cache.get(name)
        try:
            src_mtime = str(os.path.getmtime(self.data.preset_path(name)))
        except OSError:
            return None
        if cached is not None and self._preset_cache_src.get(name) == src_mtime:
            return cached
        try:
            preset = STPreset.from_dict(json.loads(raw), name=name)
        except Exception as e:
            logger.error(f"[{PLUGIN_NAME}] 解析预设 {name} 失败: {e}")
            return None
        self._preset_cache[name] = preset
        self._preset_cache_src[name] = src_mtime
        return preset

    def _effective_options(self, preset: STPreset) -> BuildOptions:
        ov = self.data.get_override(preset.name)
        return BuildOptions(
            strip_catgod_markup=bool(self.config.get("strip_catgod_markup", True)),
            existing_prompt_mode=self.config.get("existing_prompt_mode", "char_desc"),
            post_history_position=self.config.get("post_history_position", "context_last"),
            assistant_prefill=str(ov.get("assistant_prefill", "") or ""),
        )

    def _card_ctx(self, umo: str, preset: STPreset, sender_name: str) -> dict:
        ov = self.data.get_override(preset.name)
        card = self.data.get_card(umo) or {}
        char_name = ov.get("char_name") or card.get("name") or self.config.get("char_name") or "AI"
        user_name = ov.get("user_name") or self.config.get("user_name") or sender_name or "User"
        return {
            "char_name": str(char_name),
            "user_name": str(user_name),
            "char_description": str(card.get("description", "") or ""),
            "char_personality": str(card.get("personality", "") or ""),
            "scenario": str(card.get("scenario", "") or ""),
            "mes_example": str(card.get("mes_example", "") or ""),
        }

    # ==================================================================
    # 核心：LLM 请求钩子（priority<0 -> 在所有默认优先级插件之后执行）
    # ==================================================================
    @filter.on_llm_request(priority=-100)
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest):
        umo = event.unified_msg_origin
        preset = self._preset_for_session(umo)
        if preset is None:
            return
        # 可选扩展：合成函数防截断（默认关闭）。开启前必须检测外部工具冲突，
        # 有冲突自动旁路；v1 仅预留策略与开关，尚未挂载合成函数。
        if self.config.get("enable_synthetic_tool", False):
            try:
                from .core.guard import tools_conflict_policy
                tool_names = [t.name for t in (req.func_tool or [])] if req.func_tool else []
                policy = tools_conflict_policy(tool_names, {"st_synthetic_reply"})
                logger.debug(f"[{PLUGIN_NAME}] 合成函数策略: {policy}（v1 未实现注入，仅记录）")
            except Exception:
                pass
        # 守卫：后台静默请求（记忆总结/结构化提取等）直接放行，防止破限词
        # 污染总结任务或解析崩溃
        if should_bypass(
            conversation_present=req.conversation is not None,
            prompt=req.prompt or "",
            system_prompt=req.system_prompt or "",
            skip_background=bool(self.config.get("skip_background_requests", True)),
        ):
            return
        try:
            existing = req.system_prompt or ""
            if self.config.get("existing_prompt_mode", "head") == "off":
                existing = ""

            try:
                sender_name = event.get_sender_name() or ""
            except Exception:
                sender_name = ""

            card_info = self._card_ctx(umo, preset, sender_name)
            history = self._normalize_history(req.contexts)

            ctx = RoleplayContext(
                char_name=card_info["char_name"],
                user_name=card_info["user_name"],
                char_description=card_info["char_description"],
                char_personality=card_info["char_personality"],
                scenario=card_info["scenario"],
                mes_example=card_info["mes_example"],
                persona_description="",
                history=history,
                new_input=req.prompt or "",
                pick_salt=f"{preset.name}::{umo}",
            )

            hash_key = req.conversation.cid if req.conversation is not None else umo
            hashes = self.data.get_hashes(hash_key)
            builder = PromptBuilder(preset)
            result = builder.build(
                ctx,
                self._effective_options(preset),
                existing_system_prompt=existing,
                processed_hashes=hashes,
            )
            self.data.save_hashes(hash_key, hashes)

            req.system_prompt = result.system_prompt
            req.contexts = result.contexts
            req.prompt = result.user_prompt

            if umo in self._debug_sessions:
                self.data.save_debug(umo, {
                    "preset": preset.name,
                    "system_head": result.system_prompt[:1200],
                    "system_len": len(result.system_prompt),
                    "contexts": [
                        {"role": c["role"], "len": len(c["content"]),
                         "preview": c["content"][:200]}
                        for c in result.contexts
                    ],
                    "prompt_preview": result.user_prompt[:400],
                    "dropped": result.dropped_entries[:20],
                    "used_entries": result.used_entries,
                    "history_len": result.history_len,
                    "sampling": preset.sampling,
                })
                logger.debug(
                    f"[{PLUGIN_NAME}] {umo} 构建: system={len(result.system_prompt)}字 "
                    f"contexts={len(result.contexts)}条 prompt={len(result.user_prompt)}字 "
                    f"条目={result.used_entries}"
                )
        except Exception:
            logger.exception(f"[{PLUGIN_NAME}] 构建预设提示词失败（本次请求回退为默认行为）")

    @staticmethod
    def _normalize_history(contexts) -> list:
        out = []
        for c in contexts or []:
            if not isinstance(c, dict):
                continue
            role = c.get("role") or "user"
            if role not in ("user", "assistant", "system"):
                continue
            content = c.get("content")
            if content is None:
                continue
            out.append({"role": role, "content": content})
        return out

    # ==================================================================
    # 响应钩子：高优先级（早执行），第一时间剥离思维链/面板标签，
    # 防止下游 TTS/排版插件把免责声明或思考过程读出去。
    # 只清洗展示链，不改动 completion_text（历史保留原文）。
    # ==================================================================
    @filter.on_llm_response(priority=100)
    async def on_llm_response(self, event: AstrMessageEvent, resp: LLMResponse):
        umo = event.unified_msg_origin
        if self._preset_for_session(umo) is None:
            return
        if not self.config.get("clean_display", True):
            return
        try:
            text = resp.completion_text
            if not text:
                return
            cleaned = clean_for_display(
                text,
                strip_think=bool(self.config.get("display_strip_think", True)),
                strip_html_panels=bool(self.config.get("display_strip_html_panels", True)),
                unwrap_tags=list(self.config.get("display_unwrap_tags") or []) or None,
                strip_blocks=list(self.config.get("display_strip_blocks") or []) or None,
            )
            if self.config.get("hide_reasoning", True):
                event.set_extra("_llm_reasoning_content", None)
            if cleaned == text:
                return
            from astrbot.core.message.components import Plain
            from astrbot.core.message.message_event_result import MessageChain

            resp.result_chain = MessageChain(chain=[Plain(cleaned)])
        except Exception:
            logger.exception(f"[{PLUGIN_NAME}] 清洗展示文本失败")

    # ==================================================================
    # 指令入口
    # ==================================================================
    @filter.command("preset", alias={"tavern", "stpreset", "预设", "酒馆预设"})
    async def preset_cmd(self, event: AstrMessageEvent):
        umo = event.unified_msg_origin
        raw = (event.message_str or "").strip()
        parts = raw.split()
        # 兼容 message_str 带 wake 前缀（如 "/preset"）的情况
        if parts:
            head = parts[0].lstrip("/").lower()
            if head in COMMAND_ALIASES:
                parts = parts[1:]
        action = parts[0].lower() if parts else ""
        rest = " ".join(parts[1:]) if len(parts) > 1 else ""

        if not action:
            yield event.plain_result(self._help())
            return

        if action == "list":
            names = self.data.list_presets()
            if not names:
                yield event.plain_result("预设库为空。用 /preset import 后发送 JSON 文件导入。")
                return
            bound = self.data.get_binding(umo)
            default = (self.config.get("default_preset") or "").strip()
            lines = ["📦 预设列表:"]
            for n in names:
                mark = ""
                if n == bound:
                    mark = " ✅(本会话)"
                elif n == default:
                    mark = " 🔧(默认)"
                lines.append(f"- {n}{mark}")
            lines.append("\n切换: /preset use 名称 | 关闭: /preset off")
            yield event.plain_result("\n".join(lines))

        elif action == "use":
            name = safe_name(rest)
            if self.data.load_preset_raw(name) is None:
                yield event.plain_result(f"❌ 预设不存在: {rest}\n用 /preset list 查看列表")
                return
            self.data.set_binding(umo, name)
            preset = self._load_preset(name)
            yield event.plain_result(
                f"✅ 本会话已启用预设 [{name}]\n{preset.summary() if preset else ''}"
            )

        elif action == "off":
            self.data.set_binding(umo, "__off__")
            yield event.plain_result("✅ 本会话已关闭酒馆预设（恢复 AstrBot 默认提示词）")

        elif action == "toggle":
            cur = self.data.get_binding(umo)
            default = (self.config.get("default_preset") or "").strip()
            if cur == "__off__":
                if not default:
                    yield event.plain_result("❌ 未设置默认预设，请 /preset use 名称")
                    return
                self.data.set_binding(umo, default)
                yield event.plain_result(f"✅ 本会话已启用 [{default}]")
            elif cur:
                self.data.set_binding(umo, "__off__")
                yield event.plain_result(f"✅ 已关闭（原 [{cur}]）")
            else:
                if not default:
                    yield event.plain_result("❌ 本会话未绑定预设且无默认预设，请 /preset use 名称")
                    return
                self.data.set_binding(umo, default)
                yield event.plain_result(f"✅ 本会话已启用默认预设 [{default}]")

        elif action == "reload":
            if not event.is_admin():
                yield event.plain_result("❌ 仅管理员可重载预设")
                return
            self._preset_cache.clear()
            self._preset_cache_src.clear()
            names = self.data.list_presets()
            ok, bad = 0, []
            for n in names:
                if self._load_preset(n) is not None:
                    ok += 1
                else:
                    bad.append(n)
            msg = f"🔄 已重载预设库：成功 {ok} 个"
            if bad:
                msg += f"，失败: {', '.join(bad)}"
            yield event.plain_result(msg)

        elif action == "default":
            if not event.is_admin():
                yield event.plain_result("❌ 仅管理员可设置默认预设")
                return
            name = safe_name(rest)
            if self.data.load_preset_raw(name) is None:
                yield event.plain_result(f"❌ 预设不存在: {rest}")
                return
            self.config["default_preset"] = name
            self.config.save_config()
            yield event.plain_result(f"✅ 默认预设已设为 [{name}]（对所有未单独切换的会话生效）")

        elif action == "info":
            name = safe_name(rest) if rest else ""
            preset = self._load_preset(name) if name else self._preset_for_session(umo)
            if preset is None:
                yield event.plain_result("❌ 预设不存在或本会话未启用预设")
                return
            ov = self.data.get_override(preset.name)
            order_names = [preset.prompts[i].name or i for i in preset.order]
            lines = [f"📜 预设 [{preset.name}]", ""]
            lines.append("⚙️ 采样参数: " + (", ".join(f"{k}={v}" for k, v in preset.sampling.items()) or "无"))
            lines.append(f"🧩 条目 {len(preset.order)} 个 | 正则脚本 {len(preset.regex_scripts)} 条")
            if preset.regex_failed:
                lines.append(f"⚠️ 无法解析的正则: {', '.join(preset.regex_failed)}")
            lines.append("📝 启用条目: " + "、".join(order_names[:15]) + ("..." if len(order_names) > 15 else ""))
            if ov:
                lines.append(f"🔧 覆盖: {json.dumps(ov, ensure_ascii=False)}")
            yield event.plain_result("\n".join(lines))

        elif action == "import":
            if rest.startswith(("http://", "https://")):
                yield event.plain_result("⏬ 正在下载预设...")
                try:
                    blob, fname = await self._fetch_url_file(rest, max_mb=10)
                    yield event.plain_result(self._import_preset_bytes(blob, fname))
                except Exception as e:
                    yield event.plain_result(f"❌ 导入失败: {e}")
                return
            self._capture[umo] = {"kind": "preset", "ts": time.time()}
            yield event.plain_result("📨 请在下一条消息中发送预设 JSON 文件（5 分钟内有效，发 /preset cardoff 取消）")

        elif action == "del":
            if not event.is_admin():
                yield event.plain_result("❌ 仅管理员可删除预设")
                return
            name = safe_name(rest)
            if self.data.delete_preset(name):
                self._preset_cache.pop(name, None)
                yield event.plain_result(f"🗑 已删除预设 [{name}]")
            else:
                yield event.plain_result(f"❌ 预设不存在: {rest}")

        elif action == "set":
            kv = rest.split(None, 1)
            if len(kv) < 2:
                yield event.plain_result(
                    "用法: /preset set <user_name|char_name|assistant_prefill> <值>\n"
                    "（应用于本会话绑定的预设）"
                )
                return
            preset = self._preset_for_session(umo)
            if preset is None:
                yield event.plain_result("❌ 本会话未启用预设，先 /preset use 名称")
                return
            key, value = kv[0], kv[1]
            if key not in ("user_name", "char_name", "assistant_prefill"):
                yield event.plain_result(f"❌ 不支持的设置项: {key}")
                return
            self.data.set_override(preset.name, key, value)
            yield event.plain_result(f"✅ 预设 [{preset.name}] 的 {key} 已设置")

        elif action == "card":
            self._capture[umo] = {"kind": "card", "ts": time.time()}
            yield event.plain_result("📨 请在下一条消息中发送角色卡（JSON 或 PNG，5 分钟内有效）。"
                                     "清除已有绑定: /preset cardoff")

        elif action == "cardoff":
            self.data.set_card(umo, None)
            self._capture.pop(umo, None)
            yield event.plain_result("🗑 已清除本会话角色卡并取消导入")

        elif action == "params":
            preset = self._preset_for_session(umo)
            if preset is None:
                yield event.plain_result("❌ 本会话未启用预设")
                return
            sub = rest.split()[0].lower() if rest else ""
            if sub == "apply":
                if not event.is_admin():
                    yield event.plain_result("❌ 仅管理员可操作采样参数")
                    return
                yield event.plain_result(self._apply_sampling(preset, umo))
                return
            if sub == "restore":
                if not event.is_admin():
                    yield event.plain_result("❌ 仅管理员可操作采样参数")
                    return
                yield event.plain_result(self._restore_sampling(umo))
                return
            yield event.plain_result(
                f"⚙️ 预设 [{preset.name}] 采样参数:\n"
                + "\n".join(f"- {k}: {v}" for k, v in preset.sampling.items())
                + ("\n\n应用(管理员): /preset params apply\n恢复: /preset params restore\n"
                   "说明: v4 采样参数需写入提供商 custom_extra_body（全局生效，自动备份）"
                   if event.is_admin() else "")
            )

        elif action == "show":
            info = self.data.get_debug(umo)
            if info is None:
                yield event.plain_result("暂无构建记录。先 /preset debug on 开启调试，再对话一次。")
                return
            lines = [
                f"📜 预设: {info.get('preset')}",
                f"system({info.get('system_len')}字): {info.get('system_head')}",
                "",
                f"contexts({len(info.get('contexts', []))}条):",
            ]
            for c in info.get("contexts", [])[:10]:
                lines.append(f"  [{c['role']}|{c['len']}字] {c['preview'][:80]}")
            lines.append(f"prompt: {info.get('prompt_preview')}")
            if info.get("dropped"):
                lines.append(f"空条目(已丢弃): {', '.join(info['dropped'][:8])}")
            yield event.plain_result("\n".join(lines)[:3800])

        elif action == "debug":
            if rest == "on":
                self._debug_sessions.add(umo)
                yield event.plain_result("✅ 调试已开启，对话一次后用 /preset show 查看")
            else:
                self._debug_sessions.discard(umo)
                yield event.plain_result("调试已关闭")

        else:
            yield event.plain_result(f"❓ 未知子指令: {action}\n{self._help()}")

    # ------------------------------------------------------------------
    def _apply_sampling(self, preset: STPreset, umo: str) -> str:
        provider = self.context.get_using_provider(umo)
        if provider is None:
            return "❌ 未找到当前使用的 LLM 提供商"
        keys = [k.strip() for k in (self.config.get("sampling_keys") or
                ["temperature", "top_p", "frequency_penalty", "presence_penalty"])]
        pid = provider.provider_config.get("id", "default")
        ceb = provider.provider_config.get("custom_extra_body") or {}
        if not isinstance(ceb, dict):
            ceb = {}
        # 备份
        backup_path = os.path.join(self.data.data_dir, "custom_extra_body_backup.json")
        backups = {}
        if os.path.exists(backup_path):
            try:
                with open(backup_path, "r", encoding="utf-8") as f:
                    backups = json.load(f)
            except Exception:
                backups = {}
        backups[pid] = {"custom_extra_body": provider.provider_config.get("custom_extra_body") or {},
                        "ts": time.time()}
        with open(backup_path, "w", encoding="utf-8") as f:
            json.dump(backups, f, ensure_ascii=False, indent=1)
        # 写入
        applied = {}
        for k in keys:
            sk = "max_tokens" if k == "openai_max_tokens" else k
            if k in preset.sampling:
                ceb[sk] = preset.sampling[k]
                applied[sk] = preset.sampling[k]
        provider.provider_config["custom_extra_body"] = ceb
        try:
            self.context.get_config().save_config()
        except Exception:
            logger.exception("[tavern_preset_plus] 保存配置失败")
            return "⚠️ 参数已写入运行时，但配置保存失败（重启后可能丢失）"
        return (f"✅ 已写入提供商 [{pid}] custom_extra_body: "
                f"{json.dumps(applied, ensure_ascii=False)}\n全局生效；恢复: /preset params restore")

    def _restore_sampling(self, umo: str) -> str:
        provider = self.context.get_using_provider(umo)
        if provider is None:
            return "❌ 未找到当前使用的 LLM 提供商"
        backup_path = os.path.join(self.data.data_dir, "custom_extra_body_backup.json")
        if not os.path.exists(backup_path):
            return "❌ 没有可恢复的备份"
        try:
            with open(backup_path, "r", encoding="utf-8") as f:
                backups = json.load(f)
        except Exception:
            return "❌ 备份文件损坏"
        pid = provider.provider_config.get("id", "default")
        if pid not in backups:
            return f"❌ 提供商 [{pid}] 没有备份记录"
        provider.provider_config["custom_extra_body"] = backups[pid].get("custom_extra_body") or {}
        try:
            self.context.get_config().save_config()
        except Exception:
            logger.exception("[tavern_preset_plus] 保存配置失败")
        return f"✅ 提供商 [{pid}] 的 custom_extra_body 已恢复"

    # ------------------------------------------------------------------
    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message_capture(self, event: AstrMessageEvent):
        """文件捕获：/preset import 或 /preset card 之后发送文件即可导入。"""
        umo = event.unified_msg_origin
        cap = self._capture.get(umo)
        if not cap:
            return
        if time.time() - cap["ts"] > 300:
            self._capture.pop(umo, None)
            return
        file_comp = self._find_file(event)
        if file_comp is None:
            return
        self._capture.pop(umo, None)
        kind = cap["kind"]
        try:
            path = await file_comp.get_file()
            with open(path, "rb") as f:
                blob = f.read()
            if kind == "preset":
                msg = self._import_preset_bytes(blob, file_comp.name or "preset.json")
            else:
                msg = self._import_card_bytes(blob, file_comp.name or "card", umo)
            event.stop_event()
            yield event.plain_result(msg)
        except Exception as e:
            logger.exception(f"[{PLUGIN_NAME}] 导入失败")
            yield event.plain_result(f"❌ 导入失败: {e}")

    @staticmethod
    def _find_file(event: AstrMessageEvent) -> Optional[File]:
        for comp in event.get_messages():
            if isinstance(comp, File):
                return comp
            chain = getattr(comp, "chain", None)
            if chain:
                for sub in chain:
                    if isinstance(sub, File):
                        return sub
        return None

    # ==================================================================
    # 导入逻辑
    # ==================================================================
    def _import_preset_bytes(self, blob: bytes, filename: str) -> str:
        if filename.lower().endswith((".zip", ".rar", ".7z")):
            raise ValueError("请发送解压后的 JSON 文件")
        raw = blob.decode("utf-8-sig")
        data = json.loads(raw)
        if not isinstance(data, dict) or "prompts" not in data:
            raise ValueError("不是有效的酒馆预设 JSON（缺少 prompts 字段）")
        name = safe_name(os.path.splitext(filename)[0])
        saved = self.data.save_preset(name, raw)
        preset = STPreset.from_dict(data, name=saved)
        self._preset_cache[saved] = preset
        self._preset_cache_src[saved] = str(os.path.getmtime(self.data.preset_path(saved)))
        failed = preset.regex_failed
        warn = f"\n⚠️ {len(failed)} 条正则无法解析: {', '.join(failed[:5])}" if failed else ""
        return (f"✅ 预设 [{saved}] 导入成功\n"
                f"条目 {len(preset.order)} 个 | 正则 {len(preset.regex_scripts)} 条{warn}\n"
                f"启用: /preset use {saved}")

    def _import_card_bytes(self, blob: bytes, filename: str, umo: str) -> str:
        card = None
        if filename.lower().endswith(".png") or blob[:8] == b"\x89PNG\r\n\x1a\n":
            card = self._card_from_png(blob)
        else:
            data = json.loads(blob.decode("utf-8-sig"))
            if isinstance(data, dict):
                card = extract_card_from_json(data)
        if not card or not card.get("description"):
            raise ValueError("未能从文件中解析出角色卡内容")
        self.data.set_card(umo, card)
        return (f"✅ 角色卡 [{card.get('name') or filename}] 已绑定本会话\n"
                f"描述 {len(card.get('description', ''))} 字 | 人设 {len(card.get('personality', ''))} 字\n"
                f"发送 /preset cardoff 可清除")

    @staticmethod
    def _card_from_png(blob: bytes) -> Optional[dict]:
        """解析 PNG 角色卡（tEXt/zTXt chunk: chara=v2JSON(base64) / ccv3）。"""
        import base64
        import struct
        import zlib

        pos = 8
        result: Optional[dict] = None

        def merge(js: dict) -> dict:
            return extract_card_from_json(js)

        while pos + 8 <= len(blob):
            length = struct.unpack(">I", blob[pos:pos + 4])[0]
            ctype = blob[pos + 4:pos + 8]
            data = blob[pos + 8:pos + 8 + length]
            try:
                if ctype == b"tEXt":
                    key, _, val = data.partition(b"\x00")
                    key = key.decode("latin-1")
                    if key == "chara":
                        result = merge(json.loads(base64.b64decode(val).decode("utf-8"))) or result
                    elif key == "ccv3":
                        js = json.loads(base64.b64decode(val).decode("utf-8"))
                        d = js.get("data") if isinstance(js.get("data"), dict) else js
                        result = {
                            "name": str(d.get("name") or (result or {}).get("name", "")),
                            "description": str(d.get("description") or (result or {}).get("description", "")),
                            "personality": str(d.get("personality") or (result or {}).get("personality", "")),
                            "scenario": str(d.get("scenario") or (result or {}).get("scenario", "")),
                            "mes_example": str(d.get("mes_example") or (result or {}).get("mes_example", "")),
                            "first_mes": str(d.get("first_mes") or (result or {}).get("first_mes", "")),
                        }
                elif ctype == b"zTXt":
                    key, _, rest = data.partition(b"\x00")
                    key = key.decode("latin-1")
                    if key in ("chara", "ccv3"):
                        val = zlib.decompress(rest[1:]).decode("utf-8")
                        result = merge(json.loads(base64.b64decode(val).decode("utf-8"))) or result
            except Exception:
                pass
            if ctype == b"IEND":
                break
            pos += 12 + length
        return result

    async def _fetch_url_file(self, url: str, max_mb: float = 10):
        import urllib.request

        def _do():
            req = urllib.request.Request(url, headers={"User-Agent": "AstrBot-STPreset/1.0"})
            with urllib.request.urlopen(req, timeout=25) as r:
                blob = r.read(int(max_mb * 1024 * 1024) + 1)
            if len(blob) > max_mb * 1024 * 1024:
                raise ValueError("文件超过大小限制")
            fname = os.path.basename(url.split("?")[0]) or "download.json"
            return blob, fname

        return await asyncio.to_thread(_do)

    @staticmethod
    def _help() -> str:
        return (
            "🎭 酒馆预设插件\n"
            "────────────────\n"
            "/preset list            查看预设库\n"
            "/preset use <名称>      本会话启用预设\n"
            "/preset off             本会话关闭预设\n"
            "/preset toggle          本会话开关切换\n"
            "/preset reload          重载预设库(管理员)\n"
            "/preset info [名称]     查看预设详情\n"
            "/preset import [链接]   导入预设（发链接或之后发文件）\n"
            "/preset default <名称>  设默认预设(管理员)\n"
            "/preset set <k> <v>     设置 user_name/char_name/assistant_prefill\n"
            "/preset card            导入角色卡(JSON/PNG)绑定本会话\n"
            "/preset params [apply|restore] 采样参数查看/应用/恢复\n"
            "/preset debug on → show 构建调试\n"
            "提示: AstrBot 人设与其他插件的 system_prompt 默认保留在开头"
        )
