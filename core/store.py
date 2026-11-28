"""插件数据存储层：预设库 / 会话绑定 / 角色卡 / 幂等哈希 / 调试信息。

全部为 JSON 文件，位于 data/plugin_data/astrbot_plugin_tavern_preset/ 下。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Dict, List, Optional

_SAFE_NAME_RE = re.compile(r"[^\w\u4e00-\u9fff.-]+", re.UNICODE)


def safe_name(name: str) -> str:
    name = _SAFE_NAME_RE.sub("_", (name or "").strip())
    return name[:80] or "preset"


class JsonStore:
    """带进程内锁的简单 JSON KV 存储。"""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if not os.path.exists(path):
            self._write({})

    def _write(self, data) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    def _read(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def get(self, key: str, default=None):
        with self._lock:
            return self._read().get(key, default)

    def set(self, key: str, value) -> None:
        with self._lock:
            d = self._read()
            d[key] = value
            self._write(d)

    def delete(self, key: str) -> None:
        with self._lock:
            d = self._read()
            d.pop(key, None)
            self._write(d)

    def all(self) -> dict:
        with self._lock:
            return self._read()


class PluginData:
    def __init__(self, data_dir: str, builtin_presets_dir: Optional[str] = None):
        self.data_dir = data_dir
        self.presets_dir = os.path.join(data_dir, "presets")
        os.makedirs(self.presets_dir, exist_ok=True)
        # 插件包内置预设目录（presets/，随包分发、装好即用）
        self.builtin_presets_dir = builtin_presets_dir
        self.bindings = JsonStore(os.path.join(data_dir, "bindings.json"))
        self.overrides = JsonStore(os.path.join(data_dir, "preset_overrides.json"))
        self.processed = JsonStore(os.path.join(data_dir, "processed_hashes.json"))
        self.cards = JsonStore(os.path.join(data_dir, "cards.json"))
        self.debug = JsonStore(os.path.join(data_dir, "last_build.json"))

    # ---------------- 预设库 ----------------
    def list_presets(self) -> List[str]:
        names = set()
        for fn in os.listdir(self.presets_dir):
            if fn.endswith(".json"):
                names.add(fn[:-5])
        if self.builtin_presets_dir and os.path.isdir(self.builtin_presets_dir):
            for fn in os.listdir(self.builtin_presets_dir):
                if fn.endswith(".json"):
                    names.add(fn[:-5])
        return sorted(names)

    def preset_path(self, name: str) -> str:
        return os.path.join(self.presets_dir, safe_name(name) + ".json")

    def save_preset(self, name: str, raw: str) -> str:
        path = self.preset_path(name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(raw)
        return safe_name(name)

    def load_preset_raw(self, name: str) -> Optional[str]:
        path = self.preset_path(name)
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return f.read()
        # 回退到插件包内置预设（只读）
        if self.builtin_presets_dir:
            bpath = os.path.join(self.builtin_presets_dir, safe_name(name) + ".json")
            if os.path.exists(bpath):
                with open(bpath, "r", encoding="utf-8") as f:
                    return f.read()
        return None

    def delete_preset(self, name: str) -> bool:
        path = self.preset_path(name)
        if os.path.exists(path):
            os.remove(path)
            return True
        return False

    # ---------------- 会话绑定 ----------------
    def get_binding(self, umo: str) -> Optional[str]:
        v = self.bindings.get(umo)
        return v if isinstance(v, str) else None

    def set_binding(self, umo: str, name: Optional[str]) -> None:
        if name is None:
            self.bindings.delete(umo)
        else:
            self.bindings.set(umo, name)

    # ---------------- 每预设覆盖 ----------------
    def get_override(self, name: str) -> dict:
        v = self.overrides.get(name) or {}
        return v if isinstance(v, dict) else {}

    def set_override(self, name: str, key: str, value: str) -> None:
        d = self.get_override(name)
        d[key] = value
        self.overrides.set(name, d)

    # ---------------- 幂等哈希 ----------------
    def get_hashes(self, key: str) -> set:
        v = self.processed.get(key)
        if isinstance(v, list):
            return set(v)
        return set()

    def save_hashes(self, key: str, hashes: set) -> None:
        lst = list(hashes)[-400:]  # 上限，避免无限膨胀
        self.processed.set(key, lst)

    def prune_hash_keys(self, active_keys: List[str]) -> None:
        d = self.processed.all()
        stale = [k for k in d.keys() if k not in active_keys]
        for k in stale[:50]:
            self.processed.delete(k)

    # ---------------- 角色卡 ----------------
    def get_card(self, umo: str) -> Optional[dict]:
        v = self.cards.get(f"session::{umo}")
        return v if isinstance(v, dict) else None

    def set_card(self, umo: str, card: Optional[dict]) -> None:
        if card is None:
            self.cards.delete(f"session::{umo}")
        else:
            self.cards.set(f"session::{umo}", card)

    # ---------------- 调试 ----------------
    def save_debug(self, umo: str, info: dict) -> None:
        info = dict(info)
        info["ts"] = time.time()
        self.debug.set(umo, info)

    def get_debug(self, umo: str) -> Optional[dict]:
        v = self.debug.get(umo)
        return v if isinstance(v, dict) else None


def extract_card_from_json(data: dict) -> dict:
    """从 SillyTavern 角色卡 JSON (v2/v3) 提取标准化字段。"""
    d = data.get("data") if isinstance(data.get("data"), dict) else data
    return {
        "name": str(d.get("name") or ""),
        "description": str(d.get("description") or ""),
        "personality": str(d.get("personality") or ""),
        "scenario": str(d.get("scenario") or ""),
        "mes_example": str(d.get("mes_example") or ""),
        "first_mes": str(d.get("first_mes") or ""),
    }
