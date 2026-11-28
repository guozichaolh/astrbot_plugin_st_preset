"""酒馆预设引擎（与 AstrBot 解耦，可独立测试）。"""

from .builder import BuildOptions, BuildResult, PromptBuilder, RoleplayContext
from .cleaner import clean_for_display
from .macros import MacroEngine
from .preset import STPreset
from .regexes import PromptRegexEngine

__all__ = [
    "BuildOptions",
    "BuildResult",
    "PromptBuilder",
    "RoleplayContext",
    "MacroEngine",
    "STPreset",
    "PromptRegexEngine",
    "clean_for_display",
]
