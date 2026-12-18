"""Built-in model catalog, smart alias mappings, and routing helpers."""

from __future__ import annotations

import re
from typing import Any

MODELS: list[dict[str, Any]] = [
    {
        "id": "muse-spark",
        "object": "model",
        "owned_by": "muse",
        "description": "Muse Spark —— 文本 / 代码对话（支持流式与常用大模型别名自动路由）",
    },
    {
        "id": "muse-image",
        "object": "model",
        "owned_by": "muse",
        "description": "Muse Image —— 文生图 / 多图参考编辑（支持画幅比例与纯净无水印输出）",
    },
    {
        "id": "muse-image-2.0",
        "object": "model",
        "owned_by": "muse",
        "description": "Muse Image 2 —— 文生图 / 多图参考编辑，文字渲染更好（网页自动路由，等同 muse-image）",
    },
    {
        "id": "muse-video",
        "object": "model",
        "owned_by": "muse",
        "description": "Muse Video —— 文生视频 / 单图及多图参考生视频（最长 120 秒素材参考）",
    },
    {
        "id": "muse-video-2.0",
        "object": "model",
        "owned_by": "muse",
        "description": "Muse Video 2 —— 4–30 秒、6 种画幅、原生音画同步，支持视频编辑 / 续拍（网页自动路由，等同 muse-video）",
    },
    {
        "id": "muse-tts",
        "object": "model",
        "owned_by": "muse",
        "description": "Muse TTS —— 文本转语音 / 多语种音色合成（支持 OpenAI tts-1 与扩展音频格式）",
    },
]

BASE_MODEL_IDS = frozenset(m["id"] for m in MODELS)

MODEL_ALIASES: dict[str, str] = {
    # ---- 文本 / 代码 → muse-spark ----
    "muse-spark": "muse-spark",
    "muse-text": "muse-spark",
    "muse-chat": "muse-spark",
    "muse-llm": "muse-spark",
    "koda": "muse-spark",
    "gpt-3.5-turbo": "muse-spark",
    "gpt-4": "muse-spark",
    "gpt-4-turbo": "muse-spark",
    "gpt-4o": "muse-spark",
    "gpt-4o-mini": "muse-spark",
    "gpt-4.1": "muse-spark",
    "gpt-4.1-mini": "muse-spark",
    "gpt-4.1-nano": "muse-spark",
    "gpt-5": "muse-spark",
    "gpt-5-mini": "muse-spark",
    "gpt-5-nano": "muse-spark",
    "gpt-5-codex": "muse-spark",
    "gpt-5.4": "muse-spark",
    "o1": "muse-spark",
    "o1-mini": "muse-spark",
    "o3": "muse-spark",
    "o3-mini": "muse-spark",
    "o3-pro": "muse-spark",
    "o4-mini": "muse-spark",
    "codex": "muse-spark",
    "codex-mini-latest": "muse-spark",
    "claude-3-5-sonnet": "muse-spark",
    "claude-3-5-sonnet-latest": "muse-spark",
    "claude-3-5-sonnet-20241022": "muse-spark",
    "claude-3-7-sonnet": "muse-spark",
    "claude-sonnet-4": "muse-spark",
    "claude-sonnet-4-5": "muse-spark",
    "claude-opus-4": "muse-spark",
    "claude-opus-4-5": "muse-spark",
    "claude-opus-4-6": "muse-spark",
    "claude-3-opus": "muse-spark",
    "claude-3-haiku": "muse-spark",
    "claude-haiku-4": "muse-spark",
    "claude-haiku-4-5": "muse-spark",
    "deepseek-chat": "muse-spark",
    "deepseek-coder": "muse-spark",
    "deepseek-reasoner": "muse-spark",
    "deepseek-v3": "muse-spark",
    "deepseek-r1": "muse-spark",
    "qwen-coder": "muse-spark",
    "qwen-2.5-coder": "muse-spark",
    "qwen3-coder": "muse-spark",
    "gemini-2.5-pro": "muse-spark",
    "gemini-2.5-flash": "muse-spark",
    # ---- 生图 → muse-image ----
    "muse-image": "muse-image",
    "muse-image-2": "muse-image",
    "muse-image-2.0": "muse-image",
    "muse-image2": "muse-image",
    "muse-img": "muse-image",
    "dall-e": "muse-image",
    "dall-e-2": "muse-image",
    "dall-e-3": "muse-image",
    "gpt-image-1": "muse-image",
    "gpt-image-1.5": "muse-image",
    "flux": "muse-image",
    "midjourney": "muse-image",
    # ---- 生视频 → muse-video ----
    "muse-video": "muse-video",
    "muse-video-2": "muse-video",
    "muse-video-2.0": "muse-video",
    "muse-video2": "muse-video",
    "muse-vid": "muse-video",
    "muse-videos": "muse-video",
    "sora": "muse-video",
    "sora-2": "muse-video",
    "veo": "muse-video",
    "veo-3": "muse-video",
    "kling": "muse-video",
    "runway": "muse-video",
    "seedance": "muse-video",
    # ---- 语音合成 → muse-tts ----
    "muse-tts": "muse-tts",
    "muse-audio": "muse-tts",
    "muse-speech": "muse-tts",
    "tts-1": "muse-tts",
    "tts-1-hd": "muse-tts",
    "gpt-4o-mini-tts": "muse-tts",
    "gpt-4o-audio-preview": "muse-tts",
}

_VIDEO_PATTERN = re.compile(
    r"^(?:muse[-_]vid(?:eos?)?|muse[-_]video(?:[-_.]?2(?:\.0)?)?|sora|veo|kling|runway|seedance)(?:$|[-_.0-9:])"
)
_IMAGE_PATTERN = re.compile(
    r"^(?:muse[-_]img|muse[-_]image(?:[-_.]?2(?:\.0)?)?|dall-e|gpt-image|flux|midjourney|imagen)(?:$|[-_.0-9:])"
)
_AUDIO_PATTERN = re.compile(
    r"^(?:muse-(?:tts|audio|speech)|tts-[0-9]|gpt-4o.*-tts)(?:$|[-_.0-9:])"
)
_TEXT_PATTERN = re.compile(
    r"^(?:muse-(?:spark|text|chat|llm)|koda|gpt-(?:3\.5|4|5)|o[134](?:$|-)|codex|claude-|deepseek-|qwen|gemini-)(?:$|.*)"
)


def _normalize_model_key(name: str | None) -> str:
    n = (name or "").strip().lower()
    if "/" in n:
        prefix, rest = n.split("/", 1)
        if prefix in (
            "openai",
            "anthropic",
            "deepseek",
            "google",
            "qwen",
            "alibaba",
            "muse",
            "xai",
        ):
            n = rest.strip()
    return n


def resolve_model_known(name: str | None) -> str | None:
    """Resolve a known model or smart family alias to canonical Muse capability, else None."""
    n = _normalize_model_key(name)
    if not n:
        return None
    if n in MODEL_ALIASES:
        return MODEL_ALIASES[n]
    if _VIDEO_PATTERN.match(n):
        return "muse-video"
    if _IMAGE_PATTERN.match(n):
        return "muse-image"
    if _AUDIO_PATTERN.match(n):
        return "muse-tts"
    if _TEXT_PATTERN.match(n):
        return "muse-spark"
    return None


def resolve_model(name: str | None, default: str = "muse-spark") -> str:
    """Map model aliases / families to muse-spark, muse-image, muse-video, or muse-tts."""
    known = resolve_model_known(name)
    if known is not None:
        return known
    n = _normalize_model_key(name)
    return n or default


def model_catalog(*, include_aliases: bool = False) -> dict[str, Any]:
    """Return /v1/models payload preserving canonical Muse capabilities + aliases on demand."""
    data = [dict(m) for m in MODELS]
    seen = {m["id"] for m in data}
    default_aliases = (
        "gpt-4o",
        "gpt-4o-mini",
        "gpt-4.1",
        "gpt-5",
        "o3",
        "o4-mini",
        "claude-sonnet-4",
        "claude-opus-4",
        "claude-3-7-sonnet",
        "deepseek-chat",
        "deepseek-reasoner",
        "qwen-coder",
        "gemini-2.5-pro",
        "gemini-2.5-flash",
        "dall-e-3",
        "sora",
        "tts-1",
        "tts-1-hd",
        "gpt-4o-mini-tts",
    )
    extra_ids = (
        tuple(k for k in MODEL_ALIASES if k not in seen)
        if include_aliases
        else default_aliases
    )
    for alias in extra_ids:
        if alias in seen:
            continue
        target = MODEL_ALIASES[alias]
        data.append(
            {
                "id": alias,
                "object": "model",
                "owned_by": "muse-alias",
                "alias_for": target,
            }
        )
        seen.add(alias)
    return {"object": "list", "data": data}


def model_card(model_id: str) -> dict[str, Any] | None:
    """Lookup single model or recognized alias for GET /v1/models/{model_id}."""
    raw = (model_id or "").strip()
    if not raw:
        return None
    low = raw.lower()
    for row in MODELS:
        if row["id"] == low:
            return dict(row)
    target = resolve_model_known(raw)
    if target is None:
        return None
    return {
        "id": raw,
        "object": "model",
        "owned_by": "muse-alias",
        "alias_for": target,
    }
