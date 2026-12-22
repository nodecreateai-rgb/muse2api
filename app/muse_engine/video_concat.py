"""Video mode helpers, ffprobe inspection, and atomic ffmpeg concatenation."""

from __future__ import annotations

import base64
import json
import os
import secrets
import shutil
import subprocess
from pathlib import Path
from typing import Any

_EDIT_MODES = frozenset({"edit", "restyle", "编辑"})
_EXTEND_MODES = frozenset({"extend", "continue", "续拍", "延长"})
_BOOL_TRUE = frozenset({"1", "true", "yes", "on"})


class VideoConcatError(RuntimeError):
    """Raised when ffprobe/ffmpeg concatenation fails."""


def is_edit_mode(mode: str | None) -> bool:
    return (mode or "").strip().lower() in _EDIT_MODES


def is_extend_mode(mode: str | None) -> bool:
    return (mode or "").strip().lower() in _EXTEND_MODES


def should_videos_first(mode: str | None) -> bool:
    """Both edit and extend modes treat the base video as @Video1 at slot 0."""
    return is_edit_mode(mode) or is_extend_mode(mode)


def parse_bool_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in _BOOL_TRUE
    return False


def find_ffmpeg() -> str | None:
    return shutil.which("ffmpeg")


def find_ffprobe() -> str | None:
    return shutil.which("ffprobe")


def _parse_fps(rate: str | None) -> float:
    raw = (rate or "").strip()
    if not raw or raw in ("0/0", "0"):
        return 24.0
    if "/" in raw:
        num_s, den_s = raw.split("/", 1)
        try:
            num, den = float(num_s), float(den_s)
            if den > 0 and num > 0:
                return num / den
        except ValueError:
            return 24.0
    try:
        val = float(raw)
        return val if val > 0 else 24.0
    except ValueError:
        return 24.0


def probe_video_info(path: str, *, timeout: int = 30) -> dict[str, Any]:
    """Inspect video/audio stream specs via ffprobe."""
    ffprobe_bin = find_ffprobe()
    if not ffprobe_bin:
        return {}
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        path,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception:
        return {}
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return {}
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {}
    v_stream = next(
        (s for s in data.get("streams") or [] if s.get("codec_type") == "video"), None
    )
    a_stream = next(
        (s for s in data.get("streams") or [] if s.get("codec_type") == "audio"), None
    )
    fmt = data.get("format") or {}
    dur: float | None = None
    for cand in (fmt.get("duration"), (v_stream or {}).get("duration")):
        if cand is not None:
            try:
                val = float(cand)
                if val > 0:
                    dur = val
                    break
            except (TypeError, ValueError):
                continue
    return {
        "width": int((v_stream or {}).get("width") or 0),
        "height": int((v_stream or {}).get("height") or 0),
        "fps": _parse_fps((v_stream or {}).get("avg_frame_rate") or (v_stream or {}).get("r_frame_rate")),
        "vcodec": str((v_stream or {}).get("codec_name") or "").lower(),
        "has_audio": a_stream is not None,
        "acodec": str((a_stream or {}).get("codec_name") or "").lower(),
        "sample_rate": int((a_stream or {}).get("sample_rate") or 0),
        "channels": int((a_stream or {}).get("channels") or 0),
        "duration": dur,
    }


def _cleanup_file(path: str | None) -> None:
    if path:
        try:
            os.unlink(path)
        except OSError:
            pass


def _can_stream_copy(info_a: dict[str, Any], info_b: dict[str, Any]) -> bool:
    if not info_a or not info_b:
        return False
    if not info_a.get("width") or not info_a.get("height"):
        return False
    if info_a.get("vcodec") != "h264" or info_b.get("vcodec") != "h264":
        return False
    if info_a.get("width") != info_b.get("width") or info_a.get("height") != info_b.get("height"):
        return False
    if abs(float(info_a.get("fps") or 24.0) - float(info_b.get("fps") or 24.0)) > 0.05:
        return False
    if bool(info_a.get("has_audio")) != bool(info_b.get("has_audio")):
        return False
    if info_a.get("has_audio"):
        if info_a.get("acodec") != info_b.get("acodec"):
            return False
        if info_a.get("sample_rate") != info_b.get("sample_rate"):
            return False
        if info_a.get("channels") != info_b.get("channels"):
            return False
    return True


def _try_copy_concat(ffmpeg_bin: str, base_path: str, next_path: str, tmp_out: str, timeout: int) -> bool:
    list_path = f"{tmp_out}.list.txt"
    try:
        esc_a = base_path.replace("'", "'\\''")
        esc_b = next_path.replace("'", "'\\''")
        Path(list_path).write_text(f"file '{esc_a}'\nfile '{esc_b}'\n", encoding="utf-8")
        cmd = [
            ffmpeg_bin,
            "-y",
            "-v",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            list_path,
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            tmp_out,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return proc.returncode == 0 and os.path.isfile(tmp_out) and os.path.getsize(tmp_out) > 0
    except Exception:
        return False
    finally:
        _cleanup_file(list_path)


def _even_dim(val: int, fallback: int) -> int:
    n = int(val) if val and val > 0 else fallback
    return max(2, n - (n % 2))


def concat_videos(
    base_path: str,
    next_path: str,
    dst_path: str,
    *,
    timeout: int = 180,
) -> dict[str, Any]:
    """Concatenate base_path + next_path into dst_path (atomic replace)."""
    ffmpeg_bin = find_ffmpeg()
    if not ffmpeg_bin:
        raise VideoConcatError("未找到 ffmpeg，无法自动拼接视频")
    if not os.path.isfile(base_path):
        raise VideoConcatError(f"源视频文件不存在: {os.path.basename(base_path)}")
    if not os.path.isfile(next_path):
        raise VideoConcatError(f"续拍视频文件不存在: {os.path.basename(next_path)}")

    Path(dst_path).parent.mkdir(parents=True, exist_ok=True)
    tmp_out = f"{dst_path}.{secrets.token_hex(4)}.tmp.mp4"
    info_a = probe_video_info(base_path)
    info_b = probe_video_info(next_path)
    mode = "reencode"

    try:
        if _can_stream_copy(info_a, info_b):
            if _try_copy_concat(ffmpeg_bin, base_path, next_path, tmp_out, timeout):
                mode = "copy"

        if mode != "copy":
            _cleanup_file(tmp_out)
            w = _even_dim(info_a.get("width") or info_b.get("width") or 0, 1280)
            h = _even_dim(info_a.get("height") or info_b.get("height") or 0, 720)
            fps = max(15.0, min(60.0, float(info_a.get("fps") or info_b.get("fps") or 24.0)))
            fps_str = f"{fps:.3f}".rstrip("0").rstrip(".")
            has_a = bool(info_a.get("has_audio"))
            has_b = bool(info_b.get("has_audio"))
            any_audio = has_a or has_b

            vf_a = (
                f"[0:v]scale={w}:{h}:force_original_aspect_ratio=decrease,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps_str},format=yuv420p[v0]"
            )
            vf_b = (
                f"[1:v]scale={w}:{h}:force_original_aspect_ratio=decrease,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps_str},format=yuv420p[v1]"
            )
            filters = [vf_a, vf_b]
            cmd = [ffmpeg_bin, "-y", "-v", "error", "-i", base_path, "-i", next_path]

            if any_audio:
                dur_a = max(0.1, float(info_a.get("duration") or 1.0))
                dur_b = max(0.1, float(info_b.get("duration") or 1.0))
                if has_a:
                    filters.append("[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[a0]")
                else:
                    filters.append(f"anullsrc=r=48000:cl=stereo:d={dur_a:.3f}[a0]")
                if has_b:
                    filters.append("[1:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[a1]")
                else:
                    filters.append(f"anullsrc=r=48000:cl=stereo:d={dur_b:.3f}[a1]")
                filters.append("[v0][a0][v1][a1]concat=n=2:v=1:a=1[v][a]")
                maps = ["-map", "[v]", "-map", "[a]"]
                acodec = ["-c:a", "aac", "-b:a", "128k"]
            else:
                filters.append("[v0][v1]concat=n=2:v=1:a=0[v]")
                maps = ["-map", "[v]"]
                acodec = ["-an"]

            cmd.extend(
                [
                    "-filter_complex",
                    ";".join(filters),
                    *maps,
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "20",
                    "-pix_fmt",
                    "yuv420p",
                    *acodec,
                    "-movflags",
                    "+faststart",
                    tmp_out,
                ]
            )
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:300]
                raise VideoConcatError(f"ffmpeg 拼接失败: {detail}")

        if not os.path.isfile(tmp_out) or os.path.getsize(tmp_out) <= 0:
            raise VideoConcatError("ffmpeg 拼接未生成有效输出文件")
        os.replace(tmp_out, dst_path)
    except VideoConcatError:
        _cleanup_file(tmp_out)
        raise
    except Exception as exc:
        _cleanup_file(tmp_out)
        raise VideoConcatError(f"ffmpeg 拼接异常: {exc}") from exc

    out_info = probe_video_info(dst_path)
    total_dur = out_info.get("duration")
    if total_dur is None and info_a.get("duration") and info_b.get("duration"):
        total_dur = float(info_a["duration"]) + float(info_b["duration"])
    return {
        "path": dst_path,
        "size": os.path.getsize(dst_path),
        "duration": round(float(total_dur), 2) if total_dur else None,
        "width": out_info.get("width") or info_a.get("width") or None,
        "height": out_info.get("height") or info_a.get("height") or None,
        "mode": mode,
    }


def materialize_data_uri_video(data_uri: str, target_dir: str) -> str | None:
    """Decode first video data URI into a temporary file for concatenation."""
    if not data_uri.startswith("data:video/") or "," not in data_uri:
        return None
    head, payload = data_uri.split(",", 1)
    mime = head[5:].split(";", 1)[0].strip().lower()
    ext = {"video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm", "video/3gpp": ".3gp"}.get(mime, ".mp4")
    try:
        raw = base64.b64decode(payload.strip(), validate=True) if ";base64" in head.lower() else b""
    except Exception:
        return None
    if not raw:
        return None
    Path(target_dir).mkdir(parents=True, exist_ok=True)
    tmp = os.path.join(target_dir, f".concat_src_{secrets.token_hex(6)}{ext}")
    Path(tmp).write_bytes(raw)
    return tmp
