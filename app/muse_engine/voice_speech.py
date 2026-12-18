"""Speech prompt formatting, text normalization, and voice preview cache."""

from __future__ import annotations

import logging
import os
import re
import secrets
import shutil
import threading
from pathlib import Path
from typing import Any

from app.config import DATA_DIR
from app.muse_engine.audio_format import process_speech_audio
from app.muse_engine.voices import (
    get_voice_language_code,
    get_voice_language_group,
    has_multiple_language_groups,
)

logger = logging.getLogger("muse-proxy.speech")

VOICE_PREVIEW_DIR = DATA_DIR / "voice_previews"

_TAG_RE = re.compile(r"\[([^\[\]]*)\]")
_JA_LANGS = {"ja", "jp", "jpn", "japanese"}

_FULLWIDTH_ALNUM_TRANS = str.maketrans(
    {
        **{chr(0xFF10 + i): chr(0x30 + i) for i in range(10)},
        **{chr(0xFF21 + i): chr(0x41 + i) for i in range(26)},
        **{chr(0xFF41 + i): chr(0x61 + i) for i in range(26)},
    }
)

_CJK_SPACE_OR_DECOR_RE = re.compile(r"[\u3000\u30FB\uFF65※★☆♪♫→←⇒■●◆▼／]+")
_CJK_QUOTE_RE = re.compile(r"[「」『』＂＇]+")
_CJK_LEADING_OPEN_BRACKET_RE = re.compile(r"^\s*[（【［｛〈《〔≪]+\s*")
_CJK_TRAILING_CLOSE_BRACKET_RE = re.compile(r"\s*[）】］｝〉》〕≫]+\s*$")
_CJK_OPEN_BRACKET_RE = re.compile(r"[（【［｛〈《〔≪]+")
_CJK_CLOSE_BRACKET_RE = re.compile(r"[）】］｝〉》〕≫]+")
_CJK_WAVE_RANGE_RE = re.compile(r"(?<=[\d時分秒日月年円人個回])\s*[〜～]+\s*(?=\d)")
_CJK_WAVE_KANA_RE = re.compile(r"(?<=[\u3040-\u309F\u30A0-\u30FF])[〜～]+")
_CJK_WAVE_REST_RE = re.compile(r"[〜～]+")
_CJK_ELLIPSIS_END_RE = re.compile(r"[…⋯︙‥]+\s*$")
_CJK_ELLIPSIS_RE = re.compile(r"[…⋯︙‥]+")
_CJK_DASH_START_RE = re.compile(r"^\s*[―—─–－]+\s*")
_CJK_DASH_END_RE = re.compile(r"\s*[―—─–－]+\s*$")
_CJK_DASH_RE = re.compile(r"[―—─–－]+")

_COMMON_TAG_MAP: dict[str, str] = {
    "sighs": "Haiz...",
    "gasps": "Huh!",
    "coughs": "Hm hm!",
    "pause": "...",
    "long pause": "...",
}

_VI_TAG_MAP: dict[str, str] = {
    **_COMMON_TAG_MAP,
    "laughs": ", hơ hơ,",
    "chuckles": ", hơ hơ,",
    "giggles": ", hơ hơ,",
    "clears throat": ", ừm,",
    "sneezes": "Hắt xì!",
}

_DEFAULT_TAG_MAP: dict[str, str] = {
    **_COMMON_TAG_MAP,
    "laughs": ", haha,",
    "chuckles": ", heh,",
    "giggles": ", heh,",
    "clears throat": ", hmm,",
    "sneezes": "Achoo!",
}

SAMPLE_TEXTS: dict[str, str] = {
    "Vietnamese": "Xin chào, đây là bản nghe thử giọng đọc để bạn kiểm tra chất lượng âm thanh.",
    "Japanese": "こんにちは、こちらは音声の品質を確認するためのサンプルボイスです。",
    "Korean": "안녕하세요, 음성 품질을 확인하기 위한 샘플 미리듣기입니다.",
    "Chinese": "你好，这是一段用于试听音质和语气的语音样本。",
    "French": "Bonjour, ceci est un court extrait vocal pour vous permettre d'écouter ma voix.",
    "Spanish": "Hola, esta es una breve muestra de voz para que puedas escuchar cómo sueno.",
    "German": "Hallo, dies ist eine kurze Stimmprobe, damit du hören kannst, wie ich klinge.",
    "Italian": "Ciao, questo è un breve campione vocale per farti ascoltare la mia voce.",
    "Portuguese": "Olá, esta é uma breve amostra de voz para você ouvir como eu soo.",
    "Russian": "Привет, это короткий образец голоса, чтобы вы могли оценить его звучание.",
    "Thai": "สวัสดีครับ นี่คือตัวอย่างเสียงพูดสั้นๆ เพื่อให้คุณทดลองฟังคุณภาพเสียง",
    "Indonesian": "Halo, ini adalah contoh suara singkat agar Anda dapat mendengar kualitas suara saya.",
    "Arabic": "مرحباً، هذه عينة صوتية قصيرة لتتمكن من سماع نبرة وجودة الصوت.",
}

DEFAULT_SAMPLE_TEXT = "Hello! This is a quick voice preview so you can hear how I sound."


def safe_preview_filename(voice_id: str, language_group: str | None = None) -> str:
    safe = re.sub(r"[^a-zA-Z0-9_-]+", "__", voice_id.strip())
    if language_group and language_group.strip():
        safe_lang = re.sub(r"[^a-zA-Z0-9_-]+", "_", language_group.strip()).strip("_")
        if safe_lang:
            return f"{safe}__{safe_lang}.mp3"
    return f"{safe}.mp3"


def get_sample_text_for_group(group: str) -> str:
    return SAMPLE_TEXTS.get(group, DEFAULT_SAMPLE_TEXT)


def _normalize_cjk_line(line: str, lang: str) -> str:
    line = line.translate(_FULLWIDTH_ALNUM_TRANS)
    line = _CJK_SPACE_OR_DECOR_RE.sub(" ", line)

    range_rep = "から" if lang in _JA_LANGS else "-"
    line = _CJK_WAVE_RANGE_RE.sub(range_rep, line)
    line = _CJK_WAVE_KANA_RE.sub("ー", line)
    line = _CJK_WAVE_REST_RE.sub(" ", line)

    line = re.sub(r"(?<=\d)．(?=\d)", ".", line)
    line = re.sub(r"(?<=\d)：(?=\d)", ":", line)
    line = re.sub(r"[：；]+", ", ", line)

    line = _CJK_QUOTE_RE.sub(" ", line)
    line = _CJK_LEADING_OPEN_BRACKET_RE.sub("", line)
    line = _CJK_TRAILING_CLOSE_BRACKET_RE.sub("", line)
    line = _CJK_OPEN_BRACKET_RE.sub(", ", line)
    line = _CJK_CLOSE_BRACKET_RE.sub(", ", line)

    line = re.sub(r"(?:！？|⁉|‼)+", "! ", line)
    line = re.sub(r"(?:？！|[⁈⁇])+", "? ", line)
    line = re.sub(r"[。｡．]+", ". ", line)
    line = re.sub(r"！+", "! ", line)
    line = re.sub(r"？+", "? ", line)
    line = re.sub(r"[、､，]+", ", ", line)

    line = _CJK_ELLIPSIS_END_RE.sub(".", line)
    line = _CJK_ELLIPSIS_RE.sub(", ", line)

    line = _CJK_DASH_START_RE.sub("", line)
    line = _CJK_DASH_END_RE.sub(".", line)
    line = _CJK_DASH_RE.sub(", ", line)
    return line


def preprocess_speech_text(text: str, language: str | None = None) -> str:
    """Convert bracket emotion tags and normalize CJK punctuation for clean TTS."""
    lang = (language or "en").strip().lower()
    tag_map = _VI_TAG_MAP if lang == "vi" else _DEFAULT_TAG_MAP

    def _replace_tag(match: re.Match[str]) -> str:
        key = re.sub(r"\s+", " ", match.group(1).strip().lower())
        mapped = tag_map.get(key)
        return f" {mapped} " if mapped else " "

    cleaned_lines: list[str] = []
    for raw_line in (text or "").splitlines():
        line = raw_line
        while _TAG_RE.search(line):
            line = _TAG_RE.sub(_replace_tag, line)
        line = _normalize_cjk_line(line, lang)
        line = re.sub(r"[ \t]+", " ", line).strip()
        line = re.sub(r"\s+([,;!?])", r"\1", line)
        line = re.sub(r"(?<!\.)\s+\.(?!\.)", ".", line)
        line = re.sub(r"\s+(\.{3})", r"\1", line)
        line = re.sub(r",\s*,+", ",", line)
        line = re.sub(r",\s*([.!?])", r"\1", line)
        line = re.sub(r"([.!?]),+", r"\1", line)
        line = re.sub(r"([!?])\.+", r"\1", line)
        line = re.sub(r",([^\s,.;!?])", r", \1", line)
        line = re.sub(r"[ \t]+", " ", line).strip()
        cleaned_lines.append(line)

    joined = "\n".join(cleaned_lines)
    joined = re.sub(r"\n{3,}", "\n\n", joined)
    return joined.strip()


def sanitize_output_filename(filename: str | None, output_format: str = "mp3") -> str:
    fmt = "wav" if (output_format or "").strip().lower() == "wav" else "mp3"
    base = os.path.basename((filename or "").strip())
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", base).strip("._-")
    if not safe:
        return f"tts-{secrets.token_hex(6)}.{fmt}"
    stem, ext = os.path.splitext(safe)
    if ext.lower() in (".mp3", ".wav"):
        safe_stem = stem.strip("._-") or f"tts-{secrets.token_hex(6)}"
        return f"{safe_stem}.{fmt}"
    return f"{safe}.{fmt}"


def build_speech_prompt(
    text: str,
    voice_id: str,
    voice_name: str,
    instructions: str | None = None,
    speed: float | None = None,
    language: str | None = None,
    output_format: str = "mp3",
    output_filename: str | None = None,
    already_preprocessed: bool = False,
) -> str:
    """Format fast CLI prompt for Muse speech synthesis."""
    lang = re.sub(r"[^a-zA-Z0-9_-]+", "", (language or "en").strip().lower()) or "en"
    fmt = "wav" if (output_format or "mp3").strip().lower() == "wav" else "mp3"
    if speed is None or speed <= 0:
        speed_pct = 100
    elif speed <= 10:
        speed_pct = round(speed * 100)
    else:
        speed_pct = round(speed)

    safe_out = sanitize_output_filename(output_filename, fmt)
    safe_voice_id = (
        (voice_id or "").replace('"', "").replace("\n", "").replace("\r", "").strip()
    )
    safe_voice_name = (
        (voice_name or safe_voice_id).replace("\n", " ").replace("\r", " ").strip()
    )
    spoken_text = (
        (text or "").strip()
        if already_preprocessed
        else preprocess_speech_text(text, lang)
    )
    extra_inst = (instructions or "").replace("\r", " ").strip()
    style_block = f"Delivery instructions: {extra_inst}\n" if extra_inst else ""

    return (
        "Generate an audio speech file using this exact command, do not read any skill files first:\n\n"
        f'/opt/hatch/bin/tts speak --voice "{safe_voice_id}" --language {lang} --speed {speed_pct} '
        f"--format {fmt} --output ~/workspace/your_files/{safe_out} --text-stdin\n\n"
        f"Voice: {safe_voice_name} ({safe_voice_id})\n"
        f"Language: {lang}\n"
        f"Speed: {speed_pct}\n"
        f"Format: {fmt}\n"
        f"{style_block}\n"
        "Text to speak (already converted, read exactly as written, no bracket tags left):\n"
        f"{spoken_text}"
    )


def preview_cache_dir() -> Path:
    VOICE_PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    return VOICE_PREVIEW_DIR


_PREVIEW_LOCKS: dict[str, threading.Lock] = {}
_PREVIEW_LOCKS_GUARD = threading.Lock()


def preview_filename(voice_id: str, language_group: str | None = None) -> str:
    suffix = language_group if (language_group and has_multiple_language_groups(voice_id)) else None
    return safe_preview_filename(voice_id, suffix)


def preview_path(voice_id: str, language_group: str | None = None) -> Path:
    return preview_cache_dir() / preview_filename(voice_id, language_group)


def is_preview_cached(voice_id: str, language_group: str | None = None) -> bool:
    p = preview_path(voice_id, language_group)
    return p.is_file() and p.stat().st_size > 0


def get_or_generate_preview(
    voice_info: dict[str, Any],
    *,
    refresh: bool = False,
    timeout: float = 180.0,
) -> dict[str, Any]:
    """Return cached preview MP3 or generate via Muse engine."""
    from app.muse_engine.service import run_generation

    voice_id = str(voice_info["id"])
    voice_name = str(voice_info.get("name") or voice_id)
    lang_group = get_voice_language_group(voice_info)
    sample_text = get_sample_text_for_group(lang_group)
    fname = preview_filename(voice_id, lang_group)
    dst_path = preview_path(voice_id, lang_group)

    if not refresh and dst_path.is_file() and dst_path.stat().st_size > 0:
        return {
            "voice_id": voice_id,
            "voice_name": voice_name,
            "language_group": lang_group,
            "sample_text": sample_text,
            "filename": fname,
            "file_path": str(dst_path),
            "cached": True,
            "bytes": dst_path.stat().st_size,
        }

    with _PREVIEW_LOCKS_GUARD:
        vlock = _PREVIEW_LOCKS.setdefault(fname, threading.Lock())

    with vlock:
        if not refresh and dst_path.is_file() and dst_path.stat().st_size > 0:
            return {
                "voice_id": voice_id,
                "voice_name": voice_name,
                "language_group": lang_group,
                "sample_text": sample_text,
                "filename": fname,
                "file_path": str(dst_path),
                "cached": True,
                "bytes": dst_path.stat().st_size,
            }

        out_name = f"tts-prev-{secrets.token_hex(4)}.mp3"
        prompt = build_speech_prompt(
            text=sample_text,
            voice_id=voice_id,
            voice_name=voice_name,
            language=get_voice_language_code(voice_info),
            output_format="mp3",
            output_filename=out_name,
        )
        res, _acc_id = run_generation(
            prompt,
            "audio",
            int(timeout),
            expected_filename=out_name,
        )
        src_path = str(res["path"])
        processed_path, _, _ = process_speech_audio(src_path, "mp3", normalize=True)
        tmp_path = str(dst_path) + ".tmp"
        shutil.copyfile(processed_path, tmp_path)
        os.replace(tmp_path, dst_path)
        for cleanup_path in {src_path, processed_path}:
            try:
                if cleanup_path and os.path.isfile(cleanup_path):
                    os.remove(cleanup_path)
            except OSError:
                pass
        return {
            "voice_id": voice_id,
            "voice_name": voice_name,
            "language_group": lang_group,
            "sample_text": sample_text,
            "filename": fname,
            "file_path": str(dst_path),
            "cached": False,
            "bytes": dst_path.stat().st_size,
        }
