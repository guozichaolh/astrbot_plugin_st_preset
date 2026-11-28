"""Offline HTTP & controller unit tests for the embedded WebUI (webui/server.py)."""

from __future__ import annotations

import asyncio
import base64
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))

from astrbot_plugin_st_preset.main import STPresetPlugin  # noqa: E402
from astrbot_plugin_st_preset.webui.server import WebUIServer  # noqa: E402


def _sample_preset() -> dict[str, Any]:
    return {
        "temperature": 1.1,
        "top_p": 0.95,
        "prompts": [
            {
                "identifier": "vars_init",
                "name": "变量初始化",
                "role": "system",
                "content": "{{setvar::mood::warm}}{{// ignored comment}}",
            },
            {
                "identifier": "pre_block",
                "name": "前置框架",
                "role": "system",
                "content": "Framework mood={{getvar::mood}} for {{char}}.",
            },
            {"identifier": "charDescription", "name": "Char Desc", "marker": True},
            {
                "identifier": "post_block",
                "name": "人设后规则",
                "role": "system",
                "content": "Address {{user}} naturally.",
            },
            {"identifier": "chatHistory", "name": "Chat History", "marker": True},
            {
                "identifier": "post_hist",
                "name": "后置强化",
                "role": "system",
                "content": "Reply to: {{lastUserMessage}}",
            },
        ],
        "prompt_order": [
            {
                "character_id": 100001,
                "order": [
                    {"identifier": "vars_init", "enabled": True},
                    {"identifier": "pre_block", "enabled": True},
                    {"identifier": "charDescription", "enabled": True},
                    {"identifier": "post_block", "enabled": True},
                    {"identifier": "chatHistory", "enabled": True},
                    {"identifier": "post_hist", "enabled": True},
                ],
            }
        ],
        "extensions": {
            "regex_scripts": [
                {
                    "scriptName": "Wrap Input",
                    "findRegex": "/^(.*)$/s",
                    "replaceString": "<input>$1</input>",
                    "placement": [1],
                    "disabled": False,
                    "promptOnly": True,
                    "markdownOnly": False,
                }
            ]
        },
    }


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    token: str = "",
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


async def _http_json_async(url: str, **kwargs) -> tuple[int, dict[str, Any]]:
    """把阻塞的 HTTP 调用移出事件循环线程，避免与 aiohttp 后端死锁。"""
    return await asyncio.to_thread(_http_json, url, **kwargs)


async def _fetch_index_async(url: str) -> tuple[int, str]:
    def _do() -> tuple[int, str]:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")

    return await asyncio.to_thread(_do)


class TestWebUIServer(unittest.TestCase):
    """End-to-end HTTP tests against WebUIServer (auth, presets, entries, sessions, cards, lab)."""

    def test_webui_full_lifecycle_and_endpoints(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmpdir:
                tmp = Path(tmpdir)
                plugin = STPresetPlugin(
                    context=None,
                    config={
                        "webui_enabled": True,
                        "webui_host": "127.0.0.1",
                        "webui_port": 0,
                        "webui_token": "secret123",
                    },
                    plugin_dir=tmp,
                    data_dir=tmp / "data",
                )
                server = WebUIServer(plugin, host="127.0.0.1", port=0, token="secret123")
                base_url = await server.start()
                try:
                    # 1. Index HTML loads cleanly without token
                    status_i, html = await _fetch_index_async(f"{base_url}/")
                    self.assertEqual(status_i, 200)
                    self.assertIn("ST Preset Studio", html)

                    # 2. Unauthenticated API call rejected with 401
                    status, err_body = await _http_json_async(f"{base_url}/api/overview")
                    self.assertEqual(status, 401)
                    self.assertIn("error", err_body)

                    # 3. Auth status check
                    status, auth_st = await _http_json_async(
                        f"{base_url}/api/auth/status", token="secret123"
                    )
                    self.assertEqual(status, 200)
                    self.assertTrue(auth_st["auth_required"])
                    self.assertTrue(auth_st["authenticated"])

                    # 4. Upload preset via API
                    status, up = await _http_json_async(
                        f"{base_url}/api/presets/upload",
                        method="POST",
                        payload={
                            "filename": "demo_webui.json",
                            "content": json.dumps(_sample_preset(), ensure_ascii=False),
                        },
                        token="secret123",
                    )
                    self.assertEqual(status, 200)
                    self.assertEqual(up["name"], "demo_webui")

                    # 5. Inspect preset detail & toggle entry off
                    status, detail = await _http_json_async(
                        f"{base_url}/api/presets/demo_webui", token="secret123"
                    )
                    self.assertEqual(status, 200)
                    self.assertEqual(detail["sampling"]["temperature"], 1.1)
                    self.assertEqual(len(detail["entries"]), 6)

                    status, toggled = await _http_json_async(
                        f"{base_url}/api/presets/demo_webui/toggle-entry",
                        method="POST",
                        payload={"identifier": "post_block", "enabled": False},
                        token="secret123",
                    )
                    self.assertEqual(status, 200)
                    self.assertFalse(toggled["enabled"])

                    # 6. Compiler preview reflects toggled entry
                    status, preview = await _http_json_async(
                        f"{base_url}/api/presets/demo_webui/preview",
                        method="POST",
                        payload={
                            "char_name": "小星",
                            "user_name": "阿明",
                            "last_user_message": "你好",
                            "native_system_prompt": "原生人格设定",
                        },
                        token="secret123",
                    )
                    self.assertEqual(status, 200)
                    self.assertIn("Framework mood=warm for 小星.", preview["pre_persona"])
                    self.assertEqual(preview["post_persona"], "")
                    self.assertIn("原生人格设定", preview["wrapped_system_prompt"])
                    self.assertIn("Reply to: 你好", preview["post_history"])

                    # 7. Session CRUD & Character card upload
                    umo = "aiocqhttp:GroupMessage:88888"
                    status, sess = await _http_json_async(
                        f"{base_url}/api/sessions",
                        method="POST",
                        payload={"umo": umo, "enabled": True, "preset_name": "demo_webui"},
                        token="secret123",
                    )
                    self.assertEqual(status, 200)
                    self.assertTrue(sess["enabled"])

                    card_json = json.dumps(
                        {"name": "Luna", "description": "A curious silver-haired mage."}
                    ).encode("utf-8")
                    status, card_res = await _http_json_async(
                        f"{base_url}/api/cards/upload",
                        method="POST",
                        payload={
                            "umo": umo,
                            "filename": "luna.json",
                            "content_base64": base64.b64encode(card_json).decode("ascii"),
                        },
                        token="secret123",
                    )
                    self.assertEqual(status, 200)
                    self.assertEqual(card_res["card"]["name"], "Luna")

                    # 8. Cleaner & Regex lab test
                    status, lab = await _http_json_async(
                        f"{base_url}/api/tools/test-cleaner",
                        method="POST",
                        payload={
                            "text": "<thinking>草稿</thinking><game>测试正文</game>",
                            "preset_name": "demo_webui",
                            "role": "user",
                            "depth": 0,
                        },
                        token="secret123",
                    )
                    self.assertEqual(status, 200)
                    self.assertEqual(lab["cleaned_text"], "测试正文")
                    self.assertTrue(lab["regex_changed"])
                    self.assertIn("<input>", lab["regex_output"])

                    # 9. Update runtime config
                    status, cfg_res = await _http_json_async(
                        f"{base_url}/api/config",
                        method="POST",
                        payload={
                            "enable_history_denoise": False,
                            "extra_strip_tags": "custom_box, debug_tag",
                        },
                        token="secret123",
                    )
                    self.assertEqual(status, 200)
                    self.assertFalse(cfg_res["config"]["enable_history_denoise"])
                    self.assertEqual(
                        cfg_res["config"]["extra_strip_tags"],
                        ["custom_box", "debug_tag"],
                    )
                finally:
                    await server.stop()
                    self.assertFalse(server.running)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
