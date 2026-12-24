"""Prompt builders for local muse_engine image/video (aligned with muse2api)."""

from __future__ import annotations

import collections
import re
from typing import Any

from app.muse_engine.engine import MAX_REFERENCE_IMAGES, reference_kind

_KIND_LABELS = {
    "image": ("张", "图片"),
    "video": ("段", "视频"),
    "audio": ("段", "音频"),
    "document": ("份", "文档"),
}
_KIND_TOKENS = {"image": "图", "video": "视频", "audio": "音频", "document": "文档"}
_KIND_TAGS = {"image": "Image", "video": "Video", "audio": "Audio"}
_REFERENCE_TOKEN = re.compile(r"\[(?:图|视频|音频|文档)\d+\]|@(?:Image|Video|Audio)\d+", re.I)


# Muse Video 2：单段 4–30 秒，6 种画幅
VIDEO_MIN_SECONDS, VIDEO_MAX_SECONDS = 4, 30
VIDEO_RATIOS = {
    "21:9": 21 / 9,
    "16:9": 16 / 9,
    "4:3": 4 / 3,
    "1:1": 1.0,
    "3:4": 3 / 4,
    "9:16": 9 / 16,
}
_RATIO_WORDS = {
    "9:16": ("9:16", "9/16", "portrait", "vertical", "竖屏"),
    "16:9": ("16:9", "16/9", "landscape", "horizontal", "横屏"),
    "21:9": ("21:9", "21/9", "ultrawide", "ultra-wide", "cinema", "超宽"),
    "1:1": ("1:1", "1/1", "square", "正方形", "方形"),
    "4:3": ("4:3", "4/3"),
    "3:4": ("3:4", "3/4"),
}
VIDEO_RATIO_TEXT = {
    "21:9": ("21:9超宽银幕横屏", "21:9 ultra-wide cinematic landscape video，宽高比约 2.33:1，严禁生成竖屏"),
    "4:3": ("4:3横向", "4:3 landscape video，宽略大于高，严禁生成竖屏或 16:9 宽屏"),
    "1:1": ("1:1正方形", "1:1 square video，宽高完全相等，严禁生成横屏或竖屏"),
    "3:4": ("3:4竖向", "3:4 portrait video，高略大于宽，严禁生成横屏或 9:16 全屏竖版"),
}


def video_ratio(aspect_ratio: str | None, size: str | None = None) -> str | None:
    """Map aspect_ratio / size to Muse Video 2 supported 6 ratios, or nearest WxH ratio."""
    for text in ((aspect_ratio or "").strip().lower(), (size or "").strip().lower()):
        if not text:
            continue
        for ratio in ("21:9", "16:9", "9:16", "4:3", "3:4", "1:1"):
            if any(word in text for word in _RATIO_WORDS[ratio]):
                return ratio
        m = re.match(r"^(\d+(?:\.\d+)?)\s*[x×*:/]\s*(\d+(?:\.\d+)?)$", text)
        if m and float(m.group(2)) > 0:
            value = float(m.group(1)) / float(m.group(2))
            return min(VIDEO_RATIOS, key=lambda k: abs(VIDEO_RATIOS[k] - value))
    return None


def video_seconds(duration: int | None) -> int:
    """Clamp duration to Muse Video 2 range 4–30 seconds (default 6)."""
    try:
        value = int(duration) if duration else 6
    except (TypeError, ValueError):
        value = 6
    return max(VIDEO_MIN_SECONDS, min(VIDEO_MAX_SECONDS, value))


def default_video_timeout(duration: int | None, configured_timeout: int | None = None) -> int:
    """Duration-aware tiered video timeout (aligned with upstream muse2api v1.6.20):
    <=12s: 420s, 13-20s: 600s, 21-30s: 840s; honors higher configured_timeout."""
    sec = video_seconds(duration)
    if sec <= 12:
        tier = 420
    elif sec <= 20:
        tier = 600
    else:
        tier = 840
    base = int(configured_timeout or 0)
    return max(tier, base) if base > 420 else tier


def video_mode_instruction(mode: str | None, kinds: list[str]) -> str:
    """Describe reference video intent: edit (do not continue) or extend seamlessly."""
    if "video" not in kinds:
        return ""
    m = (mode or "").strip().lower()
    if m in ("edit", "restyle", "编辑"):
        return (
            "这是视频编辑任务：直接编辑 @Video1（[视频1]），不要接着它往下拍（Edit @Video1, do not continue it）；"
            "按下面的要求修改，场景、动作、镜头运动和节奏跟随 @Video1"
        )
    if m in ("extend", "continue", "续拍", "延长"):
        return (
            "这是视频续拍任务：接着 @Video1（[视频1]）的最后一帧无缝往下拍（Continue seamlessly from the end of @Video1），"
            "人物、服装、场景、光线和声音保持一致，不要重复 @Video1 已有的内容"
        )
    return ""


def videos_first(refs: list[str], kinds: list[str]) -> tuple[list[str], list[str]]:
    """Put reference videos before images/audio in edit mode so muse.ai treats video as base clip."""
    order = sorted(range(len(refs)), key=lambda i: 0 if kinds[i] == "video" else 1)
    return [refs[i] for i in order], [kinds[i] for i in order]


class PromptError(ValueError):
    pass


def _image_value(value: Any) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        candidate = (
            value.get("image_url")
            or value.get("video_url")
            or value.get("audio_url")
            or value.get("file_url")
            or value.get("url")
            or value.get("b64_json")
            or value.get("data")
        )
        if isinstance(candidate, dict):
            candidate = candidate.get("url")
        return candidate.strip() if isinstance(candidate, str) and candidate.strip() else None
    return None


def reference_list(
    images: list | None,
    legacy: list[Any],
    field: str = "images",
    extra: dict[str, list | None] | None = None,
) -> list[str]:
    primary = next((ref for value in legacy if (ref := _image_value(value))), None)
    if primary and images:
        # 兼容旧客户端：同时传 images 和 image/reference_image 时，
        # 若单图就是 images[0] 则直接忽略旧字段，不再报 400。
        first = _image_value(images[0]) if images else None
        if first and first == primary:
            primary = None
        else:
            raise PromptError(f"{field} 不能与旧版单图字段同时使用")
    groups: list[tuple[str, list]] = []
    if primary:
        groups.append((field, [primary]))
    elif images is not None:
        groups.append((field, images))
    for name, values in (extra or {}).items():
        if values is not None:
            if not isinstance(values, list):
                raise PromptError(f"{name} 必须是数组")
            groups.append((name, values))
    total = sum(len(values) for _, values in groups)
    if total > MAX_REFERENCE_IMAGES:
        raise PromptError(f"参考素材最多 {MAX_REFERENCE_IMAGES} 个（当前 {total} 个）")
    refs: list[str] = []
    for name, values in groups:
        for index, value in enumerate(values):
            ref = _image_value(value)
            if not ref:
                raise PromptError(f"{name}[{index}] 不是有效素材引用")
            refs.append(ref)
    return refs


def reference_kinds(prepared: list[str]) -> list[str]:
    out = []
    for ref in prepared:
        if ref.startswith("data:") and ";" in ref[5:]:
            mime = ref[5:].split(";", 1)[0]
            out.append(reference_kind(mime))
        else:
            out.append("image")
    return out


def _describe_kinds(kinds: list[str]) -> str:
    counts = collections.Counter(kinds)
    return "、".join(
        f"{counts[k]} {_KIND_LABELS[k][0]}{_KIND_LABELS[k][1]}"
        for k in ("image", "video", "audio", "document")
        if counts[k]
    )


def _reference_legend(kinds: list[str]) -> str:
    seen: collections.Counter = collections.Counter()
    parts = []
    for index, kind in enumerate(kinds, 1):
        seen[kind] += 1
        tag = _KIND_TAGS.get(kind)
        label = f"[{_KIND_TOKENS[kind]}{seen[kind]}]" + (f" / @{tag}{seen[kind]}" if tag else "")
        parts.append(
            f"{label} 是第 {index} 个附件（{_KIND_LABELS[kind][1]}）"
        )
    return "附件对照：" + "，".join(parts)


def build_image_prompt(
    prompt: str,
    *,
    size: str | None = None,
    aspect_ratio: str | None = None,
    resolution: str | None = None,
    quality: str | None = None,
    negative_prompt: str | None = None,
    extra: str | None = None,
    kinds: list[str] | None = None,
    ref_count: int = 0,
) -> str:
    kinds = kinds or (["image"] * ref_count)
    has_ref = ref_count > 0
    p = (prompt or "").strip()
    if has_ref and any(k != "image" for k in kinds):
        parts = [
            f"基于我本次上传附带的参考素材（{_describe_kinds(kinds)}；{_reference_legend(kinds)}；"
            f"只使用本次上传的这些附件，各附件的用途以下面的描述为准）"
            f"进行生图/编辑，输出一张图片：{p}"
        ]
    elif ref_count > 1 and _REFERENCE_TOKEN.search(p):
        parts = [
            f"基于我本次上传附带的参考图片（{_reference_legend(kinds)}）进行生图/编辑：{p}"
        ]
    elif has_ref:
        parts = [f"基于我本次上传附带的参考图片进行生图/编辑：{p}"]
    else:
        parts = [
            "全新文生图创作（当前未提供任何参考图，请勿查找历史相册或向用户索要原图，"
            f"直接根据文字描述从零绘制生成一张全新图片）：{p}"
        ]
    ar = (aspect_ratio or "").strip().lower()
    sz = (size or "").strip().lower()
    ratio = video_ratio(aspect_ratio, size)
    if ratio == "9:16" or any(k in ar or k in sz for k in ("9:16", "9/16", "portrait", "竖屏", "720x1280", "1080x1920")):
        parts.append(
            "【画面构图与比例要求】：严格 9:16 竖屏满屏画幅（9:16 vertical portrait aspect ratio，高大于宽的手机全屏竖版画面），绝对不要生成横屏，保持垂直构图"
        )
    elif ratio == "21:9" or any(k in ar or k in sz for k in ("21:9", "21/9", "ultrawide", "ultra-wide", "2560x1080")):
        parts.append("【画面构图与比例要求】：21:9 超宽银幕画幅（21:9 ultra-wide landscape aspect ratio）")
    elif ratio == "16:9" or any(k in ar or k in sz for k in ("16:9", "16/9", "landscape", "横屏", "1280x720", "1920x1080")):
        parts.append("【画面构图与比例要求】：16:9 宽屏横屏画幅（16:9 widescreen landscape aspect ratio）")
    elif ratio == "1:1" or any(k in ar or k in sz for k in ("1:1", "square", "正方形", "1024x1024")):
        parts.append("【画面构图与比例要求】：1:1 正方形画幅（1:1 square aspect ratio）")
    elif ratio == "4:3" or any(k in ar or k in sz for k in ("4:3", "4/3")):
        parts.append("【画面构图与比例要求】：4:3 比例画幅")
    elif ratio == "3:4" or any(k in ar or k in sz for k in ("3:4", "3/4")):
        parts.append("【画面构图与比例要求】：3:4 竖向画幅")
    elif aspect_ratio:
        parts.append(f"【画面构图与比例要求】：{aspect_ratio} 画面比例")
    elif size:
        parts.append(f"尺寸/比例：{size}")
    if resolution:
        parts.append(f"画质规格：{resolution}")
    if quality and str(quality).strip().lower() not in ("", "medium", "auto"):
        parts.append(f"细节品质：{quality}")
    if negative_prompt and str(negative_prompt).strip():
        parts.append(f"避免出现：{str(negative_prompt).strip()}")
    if has_ref and "image" in kinds:
        parts.append(
            "【纯净画面要求】：彻底清除并去除参考图中的所有文字、水印、签名、角标及Logo标记（clean image without any watermark, text, or logo），输出绝对纯净无字画面"
        )
    if extra:
        parts.append(str(extra))
    parts.append("请立即实际调用内置视频生成工具生成并交付本条视频，忽略任何历史待补或待生成队列，严禁只回复已加入队列")
    return "，".join(parts)


def build_video_prompt(
    prompt: str,
    *,
    duration: int | None = None,
    size: str | None = None,
    aspect_ratio: str | None = None,
    resolution: str | None = None,
    video_mode: str | None = None,
    audio: bool | None = None,
    negative_prompt: str | None = None,
    extra: str | None = None,
    kinds: list[str] | None = None,
    ref_count: int = 0,
) -> str:
    user_prompt = (prompt or "").strip()
    dur = video_seconds(duration)
    ratio = video_ratio(aspect_ratio, size)
    has_ref = ref_count > 0
    kinds = kinds or (["image"] * ref_count)
    if any(k != "image" for k in kinds):
        reference_instruction = (
            f"基于我本次上传的参考素材（{_describe_kinds(kinds)}）生成视频"
            f"（{_reference_legend(kinds)}；只使用本次上传的这些附件，严禁使用历史素材；"
            "各附件的用途以下面的描述为准）"
        )
    elif ref_count > 1 and _REFERENCE_TOKEN.search(user_prompt):
        reference_instruction = (
            f"基于我本次上传的 {ref_count} 张参考图片生成视频（{_reference_legend(kinds)}；"
            "各图片的用途以下面的描述为准，未说明时以第一张作为主要起始画面；严禁使用历史图片或其他图像）"
        )
    elif ref_count > 1:
        reference_instruction = (
            f"基于我本次上传的 {ref_count} 张参考图片生成视频（以第一张作为主要起始画面，"
            "其余图片作为主体、场景与风格参考，严禁使用历史图片或其他图像）"
        )
    else:
        reference_instruction = (
            "基于我本次上传的参考图片附件作为第一帧参考图（严禁使用历史图片或任何其他图像，"
            "必须严格以我当前刚刚上传并附带在此处的这张图片为起始帧）"
        )
    mode_note = video_mode_instruction(video_mode, kinds)
    if mode_note:
        reference_instruction = f"{reference_instruction}；{mode_note}"
    gen_word = "图生视频" if all(k == "image" for k in kinds) else "视频"
    parts: list[str] = []
    if ratio in VIDEO_RATIO_TEXT:
        zh, en = VIDEO_RATIO_TEXT[ratio]
        if has_ref:
            parts.append(
                f"{reference_instruction}：生成一个严格{zh}{gen_word}（{en}，时长严格为 {dur} 秒）：{user_prompt}"
            )
        else:
            parts.append(
                f"全新文生视频创作（纯文本全新生成，严禁参考任何历史图片或上下文）："
                f"生成一个严格{zh}视频（{en}，时长严格为 {dur} 秒）：{user_prompt}"
            )
    elif ratio == "9:16":
        if has_ref:
            parts.append(
                f"{reference_instruction}：生成一个严格9:16竖屏手机满屏的动态{gen_word}"
                f"（9:16 vertical portrait video，720x1280，时长严格为 {dur} 秒）：{user_prompt}"
            )
        else:
            parts.append(
                f"全新文生视频创作（纯文本全新生成，严禁参考任何历史图片或上下文）："
                f"生成一个严格9:16竖屏手机满屏视频（9:16 vertical portrait video，时长严格为 {dur} 秒）：{user_prompt}"
            )
    elif ratio == "16:9":
        if has_ref:
            parts.append(
                f"{reference_instruction}：生成一个16:9宽屏横屏{gen_word}"
                f"（16:9 widescreen landscape video，时长严格为 {dur} 秒）：{user_prompt}"
            )
        else:
            parts.append(
                f"全新文生视频创作（纯文本全新生成）：生成一个16:9横屏宽屏视频"
                f"（16:9 widescreen landscape video，时长严格为 {dur} 秒）：{user_prompt}"
            )
    else:
        if has_ref:
            parts.append(
                f"{reference_instruction}：生成动态{gen_word}（时长严格为 {dur} 秒）：{user_prompt}"
            )
        else:
            parts.append(
                f"全新文生视频创作（纯文本全新生成）：生成一个视频（时长严格为 {dur} 秒）：{user_prompt}"
            )
    if resolution:
        parts.append(f"画质规格：{resolution}")
    if audio is True:
        parts.append("原生音画同步：包含自然环境音、音效或匹配画面的清晰配音")
    elif audio is False:
        parts.append("静音无声画面，不要添加任何配音或背景音乐")
    if negative_prompt and str(negative_prompt).strip():
        parts.append(f"避免出现：{str(negative_prompt).strip()}")
    if extra:
        parts.append(str(extra))
    parts.append("请立即实际调用内置视频生成工具生成并交付本条视频，忽略任何历史待补或待生成队列，严禁只回复已加入队列")
    return "，".join(parts)
