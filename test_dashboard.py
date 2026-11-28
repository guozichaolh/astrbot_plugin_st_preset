"""Dashboard plugin-page Web API registration tests (2.3.0).

Verifies (offline, no AstrBot runtime):
- metadata declares a plugin_page view whose entry file exists
- _register_dashboard_apis registers the full route table via
  context.register_web_api with the plugin-name prefix
- registered handlers are callable and convert controller APIError
  results into {"error": ...} dicts (never raise to the host)
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))

import yaml  # noqa: E402

from astrbot_plugin_st_preset.main import PLUGIN_NAME, STPresetPlugin  # noqa: E402

EXPECTED_ROUTES = {
    ("/astrbot_plugin_st_preset/overview", "GET"),
    ("/astrbot_plugin_st_preset/config", "GET"),
    ("/astrbot_plugin_st_preset/config/save", "POST"),
    ("/astrbot_plugin_st_preset/presets", "GET"),
    ("/astrbot_plugin_st_preset/presets/reload", "POST"),
    ("/astrbot_plugin_st_preset/presets/upload", "POST"),
    ("/astrbot_plugin_st_preset/presets/detail", "POST"),
    ("/astrbot_plugin_st_preset/presets/delete", "POST"),
    ("/astrbot_plugin_st_preset/presets/toggle-entry", "POST"),
    ("/astrbot_plugin_st_preset/presets/preview", "POST"),
    ("/astrbot_plugin_st_preset/sessions", "GET"),
    ("/astrbot_plugin_st_preset/sessions/save", "POST"),
    ("/astrbot_plugin_st_preset/sessions/delete", "POST"),
    ("/astrbot_plugin_st_preset/cards/upload", "POST"),
    ("/astrbot_plugin_st_preset/cards/delete", "POST"),
    ("/astrbot_plugin_st_preset/tools/test-cleaner", "POST"),
    ("/astrbot_plugin_st_preset/params/apply", "POST"),
    ("/astrbot_plugin_st_preset/params/restore", "POST"),
}


class FakeContext:
    def __init__(self):
        self.registered = []

    def register_web_api(self, route, handler, methods, desc):
        self.registered.append((route, tuple(methods), handler))


class TestDashboardPage(unittest.TestCase):
    def setUp(self):
        self.ctx = FakeContext()
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.plugin = STPresetPlugin(
            context=self.ctx,
            config={},
            plugin_dir=tmp,
            data_dir=tmp / "data",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_metadata_declares_view_with_entry(self):
        meta = yaml.safe_load((PLUGIN_ROOT / "metadata.yaml").read_text(encoding="utf-8"))
        views = meta.get("views") or []
        self.assertTrue(views, "metadata 未声明 views")
        names = [v["name"] for v in views]
        self.assertIn("console", names)
        for v in views:
            self.assertEqual(v.get("target"), "plugin_page")
            self.assertFalse(v.get("actions"), "plugin_page 视图不得声明 actions")
            entry = PLUGIN_ROOT / "views" / v["name"] / "index.html"
            self.assertTrue(entry.exists(), f"缺少视图入口: {entry}")

    def test_registers_full_route_table(self):
        self.plugin._register_dashboard_apis()
        registered = {(r, m[0]) for r, m, _h in self.ctx.registered}
        for expect in EXPECTED_ROUTES:
            self.assertIn(expect, registered, f"缺少路由 {expect}")
        # 路由必须带插件名前缀
        for r, _m, _h in self.ctx.registered:
            self.assertTrue(r.startswith(f"/{PLUGIN_NAME}/"), r)

    def test_handler_returns_error_dict_instead_of_raising(self):
        self.plugin._register_dashboard_apis()
        handlers = {(r, m[0]): h for r, m, h in self.ctx.registered}
        detail = handlers[(f"/{PLUGIN_NAME}/presets/detail", "POST")]
        import asyncio

        result = asyncio.run(detail())
        # 离线环境 payload 为空 -> 控制器抛 APIError -> 包装为 {"error": ...}
        self.assertIsInstance(result, dict)
        self.assertIn("error", result)

    def test_overview_handler_returns_payload(self):
        self.plugin._register_dashboard_apis()
        handlers = {(r, m[0]): h for r, m, h in self.ctx.registered}
        overview = handlers[(f"/{PLUGIN_NAME}/overview", "GET")]
        import asyncio

        result = asyncio.run(overview())
        self.assertIsInstance(result, dict)
        self.assertIn("preset_count", result)
        self.assertIn("config", result)
        self.assertEqual(result["version"], "2.3.5")



    def test_presets_and_sessions_return_wrapped_dicts(self):
        self.plugin._register_dashboard_apis()
        handlers = {(r, m[0]): h for r, m, h in self.ctx.registered}
        import asyncio

        presets_res = asyncio.run(handlers[(f"/{PLUGIN_NAME}/presets", "GET")]())
        self.assertIsInstance(presets_res, dict)
        self.assertIn("presets", presets_res)
        self.assertIsInstance(presets_res["presets"], list)

        sessions_res = asyncio.run(handlers[(f"/{PLUGIN_NAME}/sessions", "GET")]())
        self.assertIsInstance(sessions_res, dict)
        self.assertIn("sessions", sessions_res)
        self.assertIsInstance(sessions_res["sessions"], list)

    def test_dashboard_view_is_sandbox_iframe_safe(self):
        html = (PLUGIN_ROOT / "views" / "console" / "index.html").read_text(encoding="utf-8")
        # Must wrap localStorage in try/catch helpers (sandboxed iframe lacks allow-same-origin)
        for idx, line in enumerate(html.splitlines(), 1):
            if "localStorage." in line:
                self.assertIn("try {", line, f"Bare localStorage call on line {idx}: {line}")
        # Must map POST config/sessions to config/save and sessions/save
        self.assertIn("config/save", html)
        self.assertIn("sessions/save", html)
        # Must not call window.confirm() directly (blocked in sandboxed iframe)
        self.assertNotIn("if (!confirm(", html)

if __name__ == "__main__":
    unittest.main(verbosity=2)
