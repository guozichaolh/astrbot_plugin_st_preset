"""Response cleaning and non-destructive in-memory history denoising."""

from __future__ import annotations

import copy
import re
from typing import Any, Iterable

DEFAULT_EMPTY_FALLBACK = "（回复内容被截断或仅包含思考过程，请重试或输入“继续”）"

# Built-in non-body XML/tag blocks stripped from LLM responses and assistant history.
DEFAULT_STRIP_TAGS: tuple[str, ...] = (
    "thinking",
    "think",
    "think_nya",
    "report_nya",
    "disclaimer",
    "Reference_Example",
    "summary",
    "options",
    "comment",
    "small",
    "SUOT",
)

# Tags whose wrapper should be removed while keeping inner body text intact.
DEFAULT_UNWRAP_TAGS: tuple[str, ...] = ("game",)

_INTERLEAVING_BLOCK_RE = re.compile(
    r"<Interleaving\b[^>]*>([\s\S]*?)</Interleaving\s*>",
    re.IGNORECASE,
)
_INTERLEAVING_UNCLOSED_RE = re.compile(
    r"<Interleaving\b[^>]*>([\s\S]*)$",
    re.IGNORECASE,
)
_INNER_THINK_CHECK_RE = re.compile(
    r"<(?:thinking|think|think_nya)\b",
    re.IGNORECASE,
)
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")


def _build_tag_alternation(tags: Iterable[str]) -> str:
    cleaned = [re.escape(t.strip()) for t in tags if isinstance(t, str) and t.strip()]
    return "|".join(dict.fromkeys(cleaned))


def _strip_tags_core(
    text: str,
    *,
    strip_tags: Iterable[str] = DEFAULT_STRIP_TAGS,
    unwrap_tags: Iterable[str] = DEFAULT_UNWRAP_TAGS,
) -> str:
    """Strip non-body tag blocks (paired & truncated/unclosed) and unwrap body containers."""
    if not text:
        return ""

    result = text
    strip_alt = _build_tag_alternation(strip_tags)
    unwrap_alt = _build_tag_alternation(unwrap_tags)

    # 1. Handle <Interleaving> intelligently:
    #    - If it wraps interleaved <thinking> + story prose, strip inner thinking blocks
    #      and keep the prose by unwrapping <Interleaving>.
    #    - If it contains NO <thinking> tags and there is body text outside it, treat it
    #      as a pure non-body reasoning block and strip it completely.
    if re.search(r"<Interleaving\b", result, re.IGNORECASE):
        has_text_outside = bool(_INTERLEAVING_BLOCK_RE.sub("", result).strip())

        def _handle_interleaving(match: re.Match[str]) -> str:
            inner = match.group(1)
            if _INNER_THINK_CHECK_RE.search(inner):
                # Interleaved thinking + prose: keep inner so step 2 strips <thinking> only.
                return inner
            if has_text_outside:
                # Pure non-body <Interleaving> block alongside body text outside.
                return ""
            # Entire response was wrapped in <Interleaving> without inner <thinking>.
            return ""

        result = _INTERLEAVING_BLOCK_RE.sub(_handle_interleaving, result)
        # Handle truncated unclosed <Interleaving>
        if re.search(r"<Interleaving\b", result, re.IGNORECASE):
            def _handle_unclosed_interleaving(match: re.Match[str]) -> str:
                inner = match.group(1)
                if _INNER_THINK_CHECK_RE.search(inner):
                    return inner
                return ""

            result = _INTERLEAVING_UNCLOSED_RE.sub(_handle_unclosed_interleaving, result)

    # 2. Strip paired non-body blocks (loop to handle nested same/mixed blocks).
    if strip_alt:
        paired_re = re.compile(
            rf"<({strip_alt})\b[^>]*>[\s\S]*?</\1\s*>",
            re.IGNORECASE,
        )
        for _ in range(5):
            updated = paired_re.sub("", result)
            if updated == result:
                break
            result = updated

        # 3. Strip truncated/unclosed trailing non-body blocks (e.g., cut off mid-<thinking>).
        unclosed_re = re.compile(
            rf"<(?:{strip_alt})\b[^>]*>[\s\S]*$",
            re.IGNORECASE,
        )
        result = unclosed_re.sub("", result)

        # 4. Remove any stray orphan closing tags from stripped blocks or Interleaving.
        orphan_close_re = re.compile(
            rf"</(?:{strip_alt}|Interleaving)\s*>",
            re.IGNORECASE,
        )
        result = orphan_close_re.sub("", result)

    # 5. Unwrap container tags such as <game>...</game> while preserving inner text.
    if unwrap_alt:
        unwrap_re = re.compile(
            rf"</?(?:{unwrap_alt})\b[^>]*>",
            re.IGNORECASE,
        )
        result = unwrap_re.sub("", result)

    # 6. Normalize spacing.
    result = result.replace("\r\n", "\n").replace("\r", "\n")
    result = _MULTI_NEWLINE_RE.sub("\n\n", result)
    return result.strip()


def clean_response(
    text: str | None,
    *,
    extra_strip_tags: Iterable[str] | None = None,
    fallback_text: str = DEFAULT_EMPTY_FALLBACK,
) -> str:
    """Clean LLM display text for QQ/TTS output, with non-empty fallback on truncation."""
    tags: list[str] = list(DEFAULT_STRIP_TAGS)
    if extra_strip_tags:
        tags.extend(extra_strip_tags)

    cleaned = _strip_tags_core(text or "", strip_tags=tags)
    if not cleaned:
        return fallback_text or DEFAULT_EMPTY_FALLBACK
    return cleaned


def denoise_contexts(
    contexts: list[dict[str, Any]] | None,
    *,
    extra_strip_tags: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Return a deep-copied context list with old assistant CoT/disclaimer tags stripped.

    Guarantee:
        The input ``contexts`` list and all nested dicts/lists are NEVER mutated in-place.
    """
    if not contexts:
        return []

    tags: list[str] = list(DEFAULT_STRIP_TAGS)
    if extra_strip_tags:
        tags.extend(extra_strip_tags)

    copied: list[dict[str, Any]] = copy.deepcopy(contexts)

    for msg in copied:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").lower()
        if role not in ("assistant", "model"):
            continue

        content = msg.get("content")
        if isinstance(content, str):
            if content.strip():
                cleaned = _strip_tags_core(content, strip_tags=tags)
                # Avoid turning a non-empty historical assistant turn into an empty string,
                # which some Gemini/OpenAI endpoints reject with HTTP 400.
                msg["content"] = cleaned if cleaned else "..."
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    part_text = part.get("text")
                    if isinstance(part_text, str) and part_text.strip():
                        cleaned_part = _strip_tags_core(part_text, strip_tags=tags)
                        part["text"] = cleaned_part if cleaned_part else "..."

    return copied
