"""Pure-protocol generation engine compatible with the existing CDP engine."""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import mimetypes
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from app.muse_engine.engine import (
    MuseAuthError,
    MuseEngine,
    MuseGenerationError,
    MuseProxyError,
    MAX_REFERENCE_IMAGES,
)
from app.muse_engine.protocol_client import (
    HatchProtocolClient,
    MuseNoiseClosedError,
    is_noise_disconnect_error,
)

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
WEBP_RIFF = b"RIFF"
WEBP_WEBP = b"WEBP"


def image_magic_mime(data: bytes) -> str | None:
    if not data:
        return None
    if data.startswith(PNG_MAGIC):
        return "image/png"
    if len(data) >= 12 and data.startswith(WEBP_RIFF) and data[8:12] == WEBP_WEBP:
        return "image/webp"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "image/gif"
    return None


def to_png_bytes(data: bytes) -> bytes:
    """Lossless-ish PNG re-encode for API delivery (RGBA preserved when present)."""
    import io

    from PIL import Image

    image = Image.open(io.BytesIO(data))
    if image.mode in ("RGBA", "LA"):
        converted = image
    elif image.mode == "P" and "transparency" in image.info:
        converted = image.convert("RGBA")
    else:
        converted = image.convert("RGB")
    buf = io.BytesIO()
    converted.save(buf, format="PNG", optimize=True)
    out = buf.getvalue()
    if not out.startswith(PNG_MAGIC):
        raise MuseGenerationError("PNG conversion produced invalid bytes")
    return out


def timing_deltas(marks: dict[str, float], meta: dict | None = None) -> dict[str, float]:
    """Exclusive stage durations in ms (end_mark - start_mark for that stage only)."""
    order = [
        ("session", "session_start"),
        ("wake", "wake_start"),
        ("token", "token_start"),
        ("noise", "noise_start"),
        ("subscribe", "subscribe_start"),
        ("first_event", "stream_start"),
        ("generation_done", "first_event"),
        ("fs_read", "fs_read_start"),
        ("png_convert", "png_convert_start"),
    ]
    out: dict[str, float] = {}
    for name, start in order:
        if name in marks and start in marks:
            out[name + "_ms"] = round((marks[name] - marks[start]) * 1000, 1)
    if "reuse_hit" in marks:
        out["reuse"] = 1.0
        if "stream_start" in marks:
            out["warm_to_stream_ms"] = round((marks["stream_start"] - marks["reuse_hit"]) * 1000, 1)
    if "connect_start" in marks and "subscribe" in marks:
        out["bootstrap_ms"] = round((marks["subscribe"] - marks["connect_start"]) * 1000, 1)
    elif "reuse_hit" in marks and "stream_start" in marks:
        out["bootstrap_ms"] = out.get("warm_to_stream_ms", 0.0)
    if "stream_start" in marks and "fs_read" in marks:
        out["stream_to_download_ms"] = round((marks["fs_read"] - marks["stream_start"]) * 1000, 1)
    if marks:
        out["total_marked_ms"] = round((max(marks.values()) - min(marks.values())) * 1000, 1)
    return out


FILE_REF_DEFAULT_BYTES = 10 * 1024 * 1024
FILE_REF_VIDEO_FALLBACK_BYTES = 60 * 1024 * 1024


def should_use_file_ref(size: int, mime: str, capabilities: list[Any] | None) -> bool:
    """Match consumer-web thresholds from the live protocol notes."""
    caps = {str(item) for item in (capabilities or [])}
    mime_l = (mime or "").lower()
    if mime_l.startswith("image/"):
        return False
    if mime_l.startswith("video/"):
        if "video_file_ref_ingest" in caps:
            return size >= FILE_REF_DEFAULT_BYTES
        return size >= FILE_REF_VIDEO_FALLBACK_BYTES
    return size >= FILE_REF_DEFAULT_BYTES


def _normalize_media_path(path: str) -> tuple[str, str] | None:
    if not isinstance(path, str) or not path:
        return None
    if path.startswith("sandbox://"):
        remote = path[len("sandbox://"):]
        uri = path
    elif path.startswith("workspace/"):
        remote = path
        uri = "sandbox://" + path
    else:
        return None
    if remote.startswith(("workspace/user/", "workspace/onboarding_tour/")):
        return None
    return uri, remote


def _media_candidates(value: Any, output: list[dict]) -> None:
    """Retain generated sandbox resources from presentation/resources envelopes."""
    if isinstance(value, dict):
        meta = value.get("metadata")
        if isinstance(meta, str) and meta.strip().startswith("{"):
            try:
                parsed = json.loads(meta)
            except (TypeError, ValueError, json.JSONDecodeError):
                parsed = None
            if isinstance(parsed, dict):
                value = {**value, "metadata": parsed}
                _media_candidates(parsed, output)

        path = (
            value.get("path")
            or value.get("uri")
            or value.get("image_path")
            or value.get("video_path")
            or value.get("audio_path")
        )
        normalized = _normalize_media_path(path) if isinstance(path, str) else None
        if normalized is None and isinstance(value.get("metadata"), dict):
            meta = value["metadata"]
            path = meta.get("path") or meta.get("uri")
            normalized = _normalize_media_path(path) if isinstance(path, str) else None
            if normalized is not None:
                value = {
                    **value,
                    "path": normalized[0],
                    "mime": value.get("mime") or value.get("mime_type") or meta.get("mime_type"),
                    "mime_type": value.get("mime_type") or meta.get("mime_type"),
                    "width": value.get("width") or meta.get("width"),
                    "height": value.get("height") or meta.get("height"),
                    "byte_len": value.get("byte_len") or meta.get("byte_len") or meta.get("size_bytes"),
                }
        if normalized is not None:
            uri, _remote = normalized
            resource = dict(value)
            resource["path"] = uri
            if not any(item["resource"].get("path") == uri for item in output):
                output.append({"resource": resource})
        for key, child in value.items():
            if key not in ("request", "data_base64"):
                _media_candidates(child, output)
    elif isinstance(value, list):
        for child in value:
            _media_candidates(child, output)


_IMAGE_SUFFIXES = frozenset(
    {".png", ".webp", ".jpg", ".jpeg", ".gif", ".bmp", ".avif", ".tif", ".tiff"}
)
_VIDEO_SUFFIXES = frozenset({".mp4", ".webm", ".mov", ".mkv", ".avi", ".m4v"})
_AUDIO_SUFFIXES = frozenset({".mp3", ".wav", ".ogg", ".opus", ".flac", ".m4a", ".aac", ".pcm"})


def _resource_kind(resource: dict) -> str:
    mime = str(resource.get("mime") or resource.get("mime_type") or "").lower().split(";", 1)[0].strip()
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("audio/"):
        return "audio"
    if mime.startswith("image/") and mime != "image/svg+xml":
        return "image"
    if mime and mime != "application/octet-stream":
        # Non-media MIMEs (e.g. text/markdown, text/html, application/json) must not be
        # misclassified as images and passed into Pillow/PNG conversion.
        return "other"
    path = str(
        resource.get("path")
        or resource.get("uri")
        or resource.get("image_path")
        or resource.get("video_path")
        or resource.get("audio_path")
        or ""
    )
    suffix = Path(path).suffix.lower()
    if suffix in _VIDEO_SUFFIXES:
        return "video"
    if suffix in _AUDIO_SUFFIXES:
        return "audio"
    if suffix in _IMAGE_SUFFIXES:
        return "image"
    return "other"


def _payload_device_id(payload: dict) -> str | None:
    ctx = payload.get("chat_context")
    if isinstance(ctx, dict):
        device = ctx.get("device_id")
        if device:
            return str(device)
    return None


def _event_is_ours(
    name: str,
    payload: dict[str, Any],
    *,
    node_id: str,
    ack_msg_id: str,
    turn_msg_ids: set[str],
) -> tuple[bool, bool]:
    """Return (belongs_to_task, is_foreign) for a Hatch subscribe event.

    Hatch omits chat_context on delta.text_append; those deltas correlate via the
    assistant message_id / parent_message_id announced in delta.message_start
    (or reply_to_message_id when present).
    """
    device_id = _payload_device_id(payload)
    if device_id:
        if device_id != node_id:
            return False, True
        msg_id = str(payload.get("message_id") or "")
        if msg_id and name != "message.user":
            turn_msg_ids.add(msg_id)
        return True, False

    reply_to = str(payload.get("reply_to_message_id") or "")
    msg_id = str(payload.get("message_id") or "")
    parent_id = str(payload.get("parent_message_id") or "")

    if reply_to and ack_msg_id:
        if reply_to != ack_msg_id and reply_to not in turn_msg_ids:
            return False, True
        if msg_id and name != "message.user":
            turn_msg_ids.add(msg_id)
        return True, False

    if (msg_id and msg_id in turn_msg_ids) or (parent_id and parent_id in turn_msg_ids):
        if msg_id and name != "message.user":
            turn_msg_ids.add(msg_id)
        return True, False

    if msg_id and turn_msg_ids:
        return False, True

    # Offline stubs without device_id/message_id/ack correlation.
    if not msg_id and not reply_to and not ack_msg_id:
        return True, False
    return False, False


_VIDEO_QUOTA_REFUSAL_RE = re.compile(
    r"(?:生成不了|无法生成|不能生成|还没生成|没有成片|没有可交付|启动不了|还没启动|"
    r"先不重复提交|提交也会被拦下|不会重复提交|不会拿新\s*brief\s*去试提交|没有重复探额度|不再重复探额度|"
    r"被拦下|被额度挡住|额度已达上限|还没有恢复|还没恢复|排进待补队列|已加入待生成队列|按待补队列收下|"
    r"video\s+limit\s+reached|reached\s+(?:your\s+)?(?:weekly\s+|daily\s+)?video\s+(?:generation\s+)?limit|"
    r"cannot\s+generate\s+video)",
    re.I,
)
_ASYNC_MEDIA_BLOCK_RE = re.compile(
    r"(?:配额|额度|限额|积分|上限|待补队列|待生成队列|排第\s*\d+\s*(?:项|组)|队列(?:现在|目前)?共|"
    r"生成不了|无法生成|不能生成|还没生成|没有成片|启动不了|还没启动|不会拿新\s*brief|没有重复探额度|"
    r"不支持|不允许|违规|地区受限|国家[^。！？!?\n]{0,12}不支持|"
    r"this message couldn['’]t be displayed|message formatting couldn['’]t load|\bscheduled\s+task\b|"
    r"\b(?:quota|credits?|limit\s+reached|cannot|unable|failed|overloaded|temporarily unavailable)\b)",
    re.I,
)
_ASYNC_MEDIA_ACK_RE = re.compile(
    r"(?:已(?:经)?开始生成|开始生成|正在生成|正在制作|正在渲染|生成好后|做好后|完成后发|出片后|稍后发你|直接发你|逐一发给你|先发哪个|排队生成|都在生成中|也在生成中|先交付这|"
    r"\b(?:started|starting|currently)\s+generating\b|\bgenerating\s+now\b|\brendering\s+now\b|\bi(?:'ll|\s+will)\s+send\b|\bonce\s+it(?:'s|\s+is)\s+ready\b|\bwhen\s+it(?:'s|\s+is)\s+ready\b|\bworking\s+on\s+(?:it|your\s+video|the\s+video)\b)",
    re.I,
)
_SOFT_QUOTA_CAVEAT_RE = re.compile(
    r"(?:如果[^。！？!?\n]{0,12}(?:被挡住|被拦下)|刚才提示达上限|视频额度仍在|排进待补队列|额度恢复后)",
    re.I,
)
_SERVICE_ANOMALY_RE = re.compile(
    r"(?:this message couldn['’]t be displayed|message formatting couldn['’]t load|"
    r"\bscheduled\s+task\b|\bview\s+scheduled\s+task\b|"
    r"\b50[234]\b|服务(?:那边)?暂时(?:过载|不可用)|temporarily unavailable|service unavailable|overloaded)",
    re.I,
)


def is_async_media_ack(text: str | None) -> bool:
    """Return True when the assistant acknowledged starting async media generation."""
    s = str(text or "").strip()
    if not s:
        return False
    if _SOFT_QUOTA_CAVEAT_RE.search(s) and re.search(r"已(?:经)?开始生成|started\s+generating", s, re.I):
        return True
    if _ASYNC_MEDIA_BLOCK_RE.search(s):
        return False
    return bool(_ASYNC_MEDIA_ACK_RE.search(s))


def has_soft_quota_caveat(text: str | None) -> bool:
    """Return True when an async ACK warns that video quota might still block it."""
    s = str(text or "").strip()
    if not s:
        return False
    return bool(_SOFT_QUOTA_CAVEAT_RE.search(s))


def is_video_quota_refusal(text: str | None) -> bool:
    """Return True when the assistant refuses to submit due to rolling video quota limits."""
    from app.muse_engine.quota_http import looks_like_video_quota_exhausted_text

    s = str(text or "").strip()
    if not s or not looks_like_video_quota_exhausted_text(s):
        return False
    if re.search(r"已(?:经)?开始生成|started\s+generating", s, re.I) and not re.search(
        r"还没启动|还没生成|没有成片|生成不了|启动不了", s, re.I
    ):
        return False
    return bool(_VIDEO_QUOTA_REFUSAL_RE.search(s) or looks_like_video_quota_exhausted_text(s))


def is_stale_queue_refusal(text: str | None) -> bool:
    """Return True when the assistant shelves a request into a stale workspace queue without starting."""
    from app.muse_engine.quota_http import looks_like_stale_queue_refusal

    s = str(text or "").strip()
    if not s:
        return False
    if re.search(r"已(?:经)?开始生成|started\s+generating", s, re.I) and not re.search(
        r"还没启动|还没生成|没有成片|生成不了|启动不了", s, re.I
    ):
        return False
    return looks_like_stale_queue_refusal(s)


def is_service_anomaly_text(text: str | None) -> bool:
    s = str(text or "").strip()
    return bool(s and _SERVICE_ANOMALY_RE.search(s))


def _scoped_transcript_messages(
    transcript: Any,
    *,
    node_id: str,
    marker: str | None,
    target_msg_id: str | None = None,
    ack_msg_id: str | None = None,
    trusted_parent: bool = False,
) -> list[dict[str, Any]]:
    """Return transcript messages strictly belonging to the active turn."""
    if not isinstance(transcript, dict):
        return []
    tr_reply = str(transcript.get("reply_to_message_id") or "")
    if ack_msg_id and tr_reply and tr_reply != ack_msg_id:
        return []
    messages = transcript.get("messages")
    if not isinstance(messages, list):
        return []

    has_any_device = False
    turn_start: int | None = None
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        m_dev = _payload_device_id(msg)
        if m_dev:
            has_any_device = True
        m_meta = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
        m_marker = m_meta.get("client_marker")
        m_id = str(msg.get("id") or "")
        if (
            (m_dev and m_dev == node_id)
            or (marker and m_marker == marker)
            or (target_msg_id and m_id == target_msg_id)
        ):
            if msg.get("role") == "user" or turn_start is None:
                turn_start = idx
    if turn_start is None:
        if trusted_parent and not has_any_device:
            return [m for m in messages if isinstance(m, dict)]
        return []

    scoped: list[dict[str, Any]] = []
    for msg in messages[turn_start:]:
        if not isinstance(msg, dict):
            continue
        m_dev = _payload_device_id(msg)
        if m_dev and m_dev != node_id:
            if msg.get("role") == "user":
                break
            continue
        scoped.append(msg)
    return scoped


def _scoped_media_candidates(
    event_name: str,
    payload: dict[str, Any],
    *,
    node_id: str,
    marker: str | None,
    output: list[dict],
) -> None:
    """Collect media candidates for this task without pulling older transcript turns."""
    if event_name != "delta.message_done":
        _media_candidates(payload, output)
        return

    trimmed = {k: v for k, v in payload.items() if k != "transcript"}
    _media_candidates(trimmed, output)

    for msg in _scoped_transcript_messages(
        payload.get("transcript"),
        node_id=node_id,
        marker=marker,
        target_msg_id=str(payload.get("message_id") or "") or None,
        trusted_parent=_payload_device_id(payload) == node_id,
    ):
        if msg.get("role") == "user":
            continue
        _media_candidates(msg, output)


class ProtocolEngine:
    """Noise + chat.stream; start() deliberately never launches Chromium."""

    def __init__(self, cfg):
        self.cfg = cfg
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._semaphores: dict[str, threading.Semaphore] = {}

    def start(self) -> None:
        self.cfg.ensure_dirs()

    def _normalize_image(self, value: str) -> tuple[str, str]:
        # Reuse the existing SSRF, MIME, size and video-duration policy only.
        # This is a method call, not a CDP engine instance and starts no browser.
        return MuseEngine._normalize_image(self, value)

    def _text_concurrency(self) -> int:
        try:
            from app.config import get_settings
            value = int(getattr(get_settings(), "protocol_account_text_concurrency", 1) or 1)
        except Exception:
            value = 1
        return max(1, min(value, 2))

    @contextmanager
    def _account_lock(
        self,
        account_id: str | None,
        *,
        parallel_ok: bool = False,
        expect: str | None = "image",
    ):
        key = str(account_id or "default")
        # Image/video stay serial until separately validated.
        if expect in ("image", "video") or not parallel_ok:
            with self._locks_guard:
                lock = self._locks.setdefault(key, threading.Lock())
            with lock:
                yield
            return
        limit = self._text_concurrency()
        with self._locks_guard:
            sem = self._semaphores.setdefault(key + ":text", threading.Semaphore(limit))
        if not sem.acquire(timeout=120):
            raise MuseGenerationError("同账号文本并发位已满，请稍后重试")
        try:
            yield
        finally:
            sem.release()

    async def _stream(
        self,
        cookies: dict,
        prompt: str,
        *,
        expect: str | None,
        timeout: int,
        reference_images: list[str] | None,
        proxy: dict | None,
        on_progress=None,
        on_log=None,
        account_id: str | None = None,
        use_pool: bool = True,
        marker: str | None = None,
        timeline: list | None = None,
        expected_filename: str | None = None,
    ):
        from app.muse_engine.protocol_pool import get_worker

        deadline = time.monotonic() + max(10, int(timeout))
        pooled = bool(use_pool and account_id)
        wall0 = time.perf_counter()

        def log(message: str) -> None:
            if on_log:
                try:
                    on_log(message)
                except Exception:
                    pass

        def note(event: str, **extra) -> None:
            if timeline is not None:
                timeline.append({"t_ms": round((time.perf_counter() - wall0) * 1000, 1), "event": event, **extra})

        yielded_output = False
        max_pool_attempts = 2 if pooled else 1
        for pool_attempt in range(max_pool_attempts):
            worker = None
            listener = None
            client = None
            acquired = False
            reused = False
            retry_attempt = False
            try:
                if pooled:
                    worker = get_worker(str(account_id))
                    client = await worker.acquire(cookies, proxy)
                    acquired = True
                    reused = "reuse_hit" in client.timings
                    log("复用纯协议 Noise 会话" if reused else "建立纯协议 Noise 会话（池化）")
                    note("client_ready", reused=reused)
                    node_id = client.new_task_node()
                    listener = await worker.register_listener(node_id)
                    subscription = {"payload": {"capabilities": []}}
                else:
                    client = HatchProtocolClient(cookies, proxy=proxy)
                    log("建立纯协议 Noise 会话")
                    client._mark("connect_start")
                    await client.connect()
                    local_sub_id, subscription = await client.subscribe()
                    node_id = client.node_id
                    note("client_ready", reused=False)
                items: list[dict[str, Any]] = []
                references = list(reference_images or [])
                uploaded_hashes: set[str] = set()
                skipped_paths: set[str] = set()
                if len(references) > MAX_REFERENCE_IMAGES:
                    raise MuseGenerationError(f"参考素材最多 {MAX_REFERENCE_IMAGES} 个")
                capabilities = (subscription.get("payload") or {}).get("capabilities") or []
                for index, reference in enumerate(references):
                    try:
                        encoded, mime = self._normalize_image(reference)
                        data = base64.b64decode(encoded, validate=True)
                    except (binascii.Error, ValueError) as exc:
                        raise MuseGenerationError(f"参考素材 {index + 1} 编码无效") from exc
                    uploaded_hashes.add(hashlib.sha256(data).hexdigest())
                    filename = f"reference-{index + 1}{mimetypes.guess_extension(mime) or '.bin'}"
                    if should_use_file_ref(len(data), mime, capabilities):
                        items.append(await client.upload_file_ref(data, mime, filename))
                    else:
                        items.append({
                            "type": "image" if mime.startswith("image/") else "file",
                            "mime_type": mime,
                            "data_base64": encoded,
                            "filename": filename,
                        })
                items.append({"type": "text", "text": prompt})
                client._mark("stream_start")
                body = {"items": items, "node_id": node_id, "capabilities": {}}
                if marker:
                    body["metadata"] = {"client_marker": marker}
                scan_offset = 0
                if pooled and listener is not None:
                    local_sub_id = None
                    while True:
                        try:
                            listener.queue.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                elif not pooled and local_sub_id is not None:
                    raw_pre = bytes(client.responses[local_sub_id].body)
                    pre_complete = raw_pre.rfind(b"\n")
                    if pre_complete >= 0:
                        scan_offset = pre_complete + 1
                log(f"提交 chat.stream（参考素材 {len(references)} 个）")
                note("stream_send_start", node_id=node_id, marker=marker)
                sent = await client.request("POST", "/chat/stream", body, 60)
                if sent.status != 200:
                    detail = sent.body.decode("utf-8", errors="replace").strip()[:200]
                    raise MuseGenerationError(f"chat.stream HTTP {sent.status}" + (f": {detail}" if detail else ""))
                try:
                    ack_payload = sent.json()
                except Exception:
                    ack_payload = {}
                if not isinstance(ack_payload, dict):
                    ack_payload = {}
                ack_msg_id = str(
                    ack_payload.get("reply_to_message_id") or ack_payload.get("message_id") or ""
                )
                note(
                    "stream_ack",
                    node_id=node_id,
                    message_id=str(ack_payload.get("message_id") or ""),
                    session_id=str(ack_payload.get("session_id") or ""),
                )
                if on_progress:
                    on_progress(15)
                seen: set[Any] = set()
                turn_msg_ids: set[str] = set()
                text_parts: list[str] = []
                pending_deltas: list[str] = []
                candidates: list[dict] = []
                done: dict | None = None
                done_at: float | None = None
                presentation_ready = False
                awaiting_followup_media = False
                followup_deadline: float | None = None
                soft_quota_warned = False
                last_ack_text = ""

                while time.monotonic() < deadline:
                    events = []
                    if pooled:
                        while True:
                            try:
                                events.append(listener.queue.get_nowait())
                            except asyncio.QueueEmpty:
                                break
                        if not events:
                            try:
                                events.append(await asyncio.wait_for(listener.queue.get(), timeout=0.5))
                            except asyncio.TimeoutError:
                                events = []
                    else:
                        raw = bytes(client.responses[local_sub_id].body)
                        complete = raw.rfind(b"\n", scan_offset)
                        if complete >= scan_offset:
                            for line in raw[scan_offset:complete + 1].splitlines():
                                if not line.strip():
                                    continue
                                try:
                                    events.append(json.loads(line))
                                except (ValueError, UnicodeDecodeError):
                                    continue
                            scan_offset = complete + 1
                        else:
                            try:
                                await client.wait_update(local_sub_id, 0.5)
                            except asyncio.TimeoutError:
                                pass

                    for event in events:
                        if not isinstance(event, dict):
                            continue
                        if event.get("type") == "pool_error":
                            raise MuseNoiseClosedError("Noise 连接已断开，请重试")
                        sequence = event.get("seq")
                        if sequence is not None:
                            if sequence in seen:
                                continue
                            seen.add(sequence)
                        name = str(event.get("event") or event.get("type") or "")
                        payload = event.get("payload")
                        if name == "res" or not isinstance(payload, dict):
                            continue
                        ours, foreign = _event_is_ours(
                            name,
                            payload,
                            node_id=node_id,
                            ack_msg_id=ack_msg_id,
                            turn_msg_ids=turn_msg_ids,
                        )
                        if foreign:
                            continue
                        if name == "delta.text_append":
                            if not ours:
                                continue
                            if "first_event" not in client.timings:
                                client._mark("first_event")
                                note("first_event", node_id=node_id)
                            delta = str(payload.get("text") or "")
                            if delta:
                                text_parts.append(delta)
                                if expect is None:
                                    pending_deltas.append(delta)
                        if name in (
                            "delta.presentation",
                            "delta.message_done",
                            "delta.tool_done",
                            "delta.placeholder",
                        ):
                            allow_media = ours or (
                                name == "delta.message_done"
                                and expect is not None
                                and (presentation_ready or bool(candidates))
                            ) or (
                                awaiting_followup_media
                                and expect is not None
                                and name in ("delta.presentation", "delta.message_done", "delta.tool_done")
                            )
                            if allow_media:
                                before = len(candidates)
                                _scoped_media_candidates(
                                    name,
                                    payload,
                                    node_id=node_id,
                                    marker=marker,
                                    output=candidates,
                                )
                                if name == "delta.presentation" and len(candidates) > before:
                                    if expect is None or any(
                                        _resource_kind(c["resource"]) == expect
                                        for c in candidates[before:]
                                    ):
                                        presentation_ready = True
                                        if "first_event" not in client.timings:
                                            client._mark("first_event")
                                            note("first_event", node_id=node_id, kind="presentation")
                        if name == "delta.message_done":
                            status = payload.get("status")
                            if ours and status not in (None, "completed"):
                                txt_err = "".join(text_parts).strip()[:200]
                                raise MuseGenerationError(
                                    f"Muse generation failed: {status}" + (f" ({txt_err})" if txt_err else "")
                                )
                            if ours or (expect is not None and (presentation_ready or candidates or awaiting_followup_media)):
                                if status in (None, "completed") or not ours:
                                    cur_has_expect = any(
                                        _resource_kind(c["resource"]) == expect for c in candidates
                                    ) if expect is not None else False
                                    cur_text = "".join(text_parts).strip()
                                    if expect == "video" and not cur_has_expect and is_video_quota_refusal(cur_text):
                                        snippet = cur_text[:200]
                                        raise MuseGenerationError(
                                            f"视频额度已达上限（7天/24h 滚动限制），请等待恢复或切换账号: {snippet}"
                                        )
                                    if expect == "video" and not cur_has_expect and is_stale_queue_refusal(cur_text):
                                        snippet = cur_text[:200]
                                        raise MuseGenerationError(
                                            f"助手沿用历史待补队列未发起视频生成（建议在号池对该账号执行「重置VM」）: {snippet}"
                                        )
                                    if expect in ("video", "image") and not cur_has_expect and is_service_anomaly_text(cur_text):
                                        snippet = cur_text[:200]
                                        raise MuseGenerationError(
                                            f"上游媒体服务暂时异常（未产出成品，可换号重试）: {snippet}"
                                        )
                                    if expect in ("video", "image") and not cur_has_expect and not presentation_ready and is_async_media_ack(cur_text):
                                        awaiting_followup_media = True
                                        last_ack_text = cur_text[:200]
                                        done = None
                                        done_at = None
                                        text_parts.clear()
                                        if has_soft_quota_caveat(cur_text):
                                            soft_quota_warned = True
                                            cand_dl = time.monotonic() + 90.0
                                            followup_deadline = min(deadline, cand_dl) if followup_deadline is None else min(followup_deadline, cand_dl)
                                        note("async_media_ack", node_id=node_id, soft_quota=soft_quota_warned)
                                        log("收到异步受理回执，继续等待成品推送")
                                        if on_progress:
                                            on_progress(35)
                                    else:
                                        done = payload
                                        done_at = time.monotonic()
                                        note("message_done", node_id=node_id, ours=ours)
                                        if on_progress:
                                            on_progress(85)
                        if name == "delta.message_removed" and ours:
                            raise MuseGenerationError("Muse removed the generation before completion")

                    if pending_deltas and expect is None:
                        for delta in pending_deltas:
                            yielded_output = True
                            yield {"type": "text", "text": delta}
                        pending_deltas.clear()
                    if done is not None and expect is None:
                        text = "".join(text_parts)
                        if not text:
                            content = []
                            for message in _scoped_transcript_messages(
                                done.get("transcript"),
                                node_id=node_id,
                                marker=marker,
                                target_msg_id=str(done.get("message_id") or "") or None,
                                ack_msg_id=ack_msg_id,
                                trusted_parent=True,
                            ):
                                if message.get("role") == "user":
                                    continue
                                for part in message.get("content") or []:
                                    if isinstance(part, dict) and part.get("type") == "text":
                                        content.append(str(part.get("text") or ""))
                            text = "".join(content)
                        client._mark("generation_done")
                        note("generation_done", node_id=node_id, text_len=len(text))
                        yielded_output = True
                        yield {
                            "type": "result",
                            "text": text,
                            "timings": dict(client.timings),
                            "node_id": node_id,
                            "marker": marker,
                            "timeline": list(timeline or []),
                        }
                        return
                    if expect is not None:
                        safe_expected = (
                            Path(expected_filename).name.lower()
                            if expected_filename
                            else ""
                        )
                        matching = [
                            c["resource"]
                            for c in candidates
                            if _resource_kind(c["resource"]) == expect
                        ]
                        if matching and (presentation_ready or done is not None):
                            ordered = list(reversed(matching))
                            if safe_expected:
                                exact = [
                                    r
                                    for r in ordered
                                    if Path(str(r.get("path") or r.get("uri") or "")).name.lower()
                                    == safe_expected
                                ]
                                rest = [r for r in ordered if r not in exact]
                                ordered = exact + rest
                            chosen_resource = None
                            chosen_data = None
                            for resource in ordered:
                                rpath = str(resource.get("path") or resource.get("uri") or "")
                                if rpath and rpath in skipped_paths:
                                    continue
                                data = await client.download_bytes(resource)
                                if uploaded_hashes and hashlib.sha256(data).hexdigest() in uploaded_hashes:
                                    if rpath:
                                        skipped_paths.add(rpath)
                                    continue
                                chosen_resource = resource
                                chosen_data = data
                                break
                            if chosen_resource is not None and chosen_data is not None:
                                log("检测到成品，通过 fs.read 取回")
                                client._mark("generation_done")
                                note("fs_read_done", bytes=len(chosen_data))
                                yielded_output = True
                                yield {
                                    "type": "result",
                                    "data": chosen_data,
                                    "resource": chosen_resource,
                                    "text": "".join(text_parts),
                                    "timings": dict(client.timings),
                                    "download_via": "protocol.noise.fs.read",
                                    "node_id": node_id,
                                    "marker": marker,
                                    "timeline": list(timeline or []),
                                }
                                return
                        if expect == "audio" and safe_expected and done is not None:
                            raw_name = Path(expected_filename).name
                            for direct_path in (
                                f"workspace/your_files/{raw_name}",
                                f"your_files/{raw_name}",
                            ):
                                if direct_path in skipped_paths:
                                    continue
                                try:
                                    data = await client.download_bytes({"path": direct_path})
                                except Exception:
                                    continue
                                if data:
                                    mime_guess = "audio/wav" if safe_expected.endswith(".wav") else "audio/mpeg"
                                    log("音频文件通过直读路径取回")
                                    client._mark("generation_done")
                                    note("fs_read_direct", path=direct_path, bytes=len(data))
                                    yielded_output = True
                                    yield {
                                        "type": "result",
                                        "data": data,
                                        "resource": {"path": direct_path, "mime_type": mime_guess},
                                        "text": "".join(text_parts),
                                        "timings": dict(client.timings),
                                        "download_via": "protocol.noise.fs.read.direct",
                                        "node_id": node_id,
                                        "marker": marker,
                                        "timeline": list(timeline or []),
                                    }
                                    return
                        if awaiting_followup_media and followup_deadline is not None and time.monotonic() >= followup_deadline:
                            if soft_quota_warned:
                                raise MuseGenerationError(
                                    f"视频额度已达上限（7天/24h 滚动限制），请等待恢复或切换账号: {last_ack_text}"
                                )
                            raise MuseGenerationError(
                                f"等待异步 {expect} 成品超时" + (f": {last_ack_text}" if last_ack_text else "")
                            )
                        if done is not None and done_at is not None and time.monotonic() - done_at >= 25:
                            snippet = ("".join(text_parts).strip() or last_ack_text)[:200]
                            raise MuseGenerationError(
                                f"生成完成但未收到 {expect} 成品" + (f": {snippet}" if snippet else "")
                            )
                raise MuseGenerationError("纯协议生成超时，未收到完整结果")
            except asyncio.TimeoutError:
                raise MuseGenerationError("纯协议上游请求超时") from None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                disconnect = is_noise_disconnect_error(exc)
                if pooled and worker is not None and client is not None and disconnect:
                    try:
                        await worker.invalidate_client(client)
                    except Exception:
                        pass
                if (
                    pooled
                    and reused
                    and pool_attempt + 1 < max_pool_attempts
                    and not yielded_output
                    and disconnect
                ):
                    retry_attempt = True
                    log("复用纯协议 Noise 会话已断开，正在重建连接")
                    note("pool_reconnect", reason=str(exc))
                    continue
                if disconnect and not isinstance(exc, MuseGenerationError):
                    raise MuseNoiseClosedError(
                        f"Noise 连接已断开 ({type(exc).__name__}: {exc})"
                    ) from None
                raise
            finally:
                if listener is not None and worker is not None:
                    try:
                        await worker.unregister_listener(listener.node_id)
                    except Exception:
                        pass
                if acquired and worker is not None:
                    try:
                        await worker.release()
                    except Exception:
                        pass
                elif not pooled and client is not None and not retry_attempt:
                    try:
                        await client.close()
                    except Exception:
                        pass

    def chat_stream(
        self,
        cookies: dict,
        prompt: str,
        expires: dict | None = None,
        timeout: int | None = None,
        account_id: str | None = None,
        proxy: dict | None = None,
        *,
        parallel_ok: bool = False,
        marker: str | None = None,
        timeline: list | None = None,
        use_pool: bool = True,
    ) -> Iterator[str]:
        import queue as _queue

        timeout = int(timeout or getattr(self.cfg, "chat_timeout", 300))
        timeline = timeline if timeline is not None else []
        pooled = bool(account_id and use_pool)

        with self._account_lock(account_id, parallel_ok=parallel_ok, expect=None):
            delta_q: _queue.SimpleQueue[tuple[str, Any]] = _queue.SimpleQueue()

            async def produce() -> None:
                emitted_any = False
                result_meta: dict[str, Any] = {}
                err: BaseException | None = None
                try:
                    async for event in self._stream(
                        cookies,
                        prompt,
                        expect=None,
                        timeout=timeout,
                        reference_images=None,
                        proxy=proxy,
                        account_id=account_id,
                        use_pool=pooled,
                        marker=marker,
                        timeline=timeline,
                    ):
                        if event.get("type") == "text":
                            txt = str(event.get("text") or "")
                            if txt:
                                emitted_any = True
                                delta_q.put(("delta", txt))
                        elif event.get("type") == "result":
                            result_meta = event
                            if event.get("text") and not emitted_any:
                                emitted_any = True
                                delta_q.put(("delta", str(event["text"])))
                except BaseException as exc:  # noqa: BLE001
                    err = exc
                finally:
                    delta_q.put(("done", (result_meta, err)))

            fut = None
            runner_thread = None
            if pooled:
                from app.muse_engine.protocol_pool import get_worker

                worker = get_worker(str(account_id))
                if worker._closed:
                    raise MuseGenerationError("protocol worker is closed")
                fut = asyncio.run_coroutine_threadsafe(produce(), worker.loop)
            else:
                def _run_unpooled() -> None:
                    asyncio.run(produce())

                runner_thread = threading.Thread(target=_run_unpooled, daemon=True)
                runner_thread.start()

            deadline = time.monotonic() + timeout + 60
            meta: dict[str, Any] = {}
            err: BaseException | None = None
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise MuseGenerationError("纯协议上游请求超时")
                    try:
                        kind, payload = delta_q.get(timeout=min(remaining, 1.0))
                    except _queue.Empty:
                        if fut is not None and fut.done():
                            err = fut.exception()
                            break
                        continue
                    if kind == "delta":
                        yield payload
                    elif kind == "done":
                        meta, err = payload
                        break
            finally:
                if err is None and meta.get("timings") is not None:
                    timeline.append({"timings_ms": timing_deltas(meta.get("timings") or {})})
                if fut is not None and not fut.done():
                    fut.cancel()
                if runner_thread is not None:
                    runner_thread.join(timeout=2)

            if err is not None:
                if isinstance(err, (MuseAuthError, MuseProxyError, MuseGenerationError)):
                    raise err
                if is_noise_disconnect_error(err):
                    raise MuseNoiseClosedError(
                        f"Noise 连接已断开 ({type(err).__name__}: {err})"
                    ) from None
                raise MuseGenerationError(f"纯协议对话失败 ({type(err).__name__})") from None

    def generate(
        self,
        cookies: dict,
        prompt: str,
        expect: str = "image",
        timeout: int = 240,
        expires: dict | None = None,
        account_id: str | None = None,
        on_progress=None,
        reference_image: str | None = None,
        reference_images: list[str] | None = None,
        stop_event=None,
        on_log=None,
        fingerprint: dict | None = None,
        proxy: dict | None = None,
        *,
        parallel_ok: bool = False,
        marker: str | None = None,
        use_pool: bool = True,
        expected_filename: str | None = None,
    ) -> dict:
        if expect not in ("image", "video", "audio"):
            raise MuseGenerationError(f"Unsupported generation type: {expect}")
        references = list(reference_images or ([] if not reference_image else [reference_image]))
        timeline: list = []
        with self._account_lock(account_id, parallel_ok=False, expect=expect):
            async def collect() -> dict:
                result = None
                async for event in self._stream(
                    cookies,
                    prompt,
                    expect=expect,
                    timeout=timeout,
                    reference_images=references,
                    proxy=proxy,
                    on_progress=on_progress,
                    on_log=on_log,
                    account_id=account_id,
                    use_pool=use_pool and bool(account_id),
                    marker=marker,
                    timeline=timeline,
                    expected_filename=expected_filename,
                ):
                    if event.get("type") == "result":
                        result = event
                if result is None:
                    raise MuseGenerationError("纯协议会话未返回生成结果")
                return result

            try:
                if account_id and use_pool:
                    from app.muse_engine.protocol_pool import get_worker
                    result = get_worker(str(account_id)).call(collect(), timeout=int(timeout) + 120)
                else:
                    result = asyncio.run(collect())
            except (MuseAuthError, MuseProxyError, MuseGenerationError):
                raise
            except Exception as exc:
                if is_noise_disconnect_error(exc):
                    raise MuseNoiseClosedError(
                        f"Noise 连接已断开 ({type(exc).__name__}: {exc})"
                    ) from None
                raise MuseGenerationError("纯协议生成失败") from None
            data = result["data"]
            resource = result["resource"]
            mime = str(resource.get("mime") or resource.get("mime_type") or "")
            remote = str(resource.get("path") or resource.get("uri") or "")
            source_mime = image_magic_mime(data) or mime
            converted_from = None
            marks = dict(result.get("timings") or {})
            if expect == "image":
                if not data.startswith(PNG_MAGIC):
                    marks["png_convert_start"] = time.perf_counter()
                    try:
                        data = to_png_bytes(data)
                    except Exception as exc:
                        raise MuseGenerationError(
                            f"无法将上游图片转换为 PNG ({type(exc).__name__})"
                        ) from None
                    marks["png_convert"] = time.perf_counter()
                    converted_from = source_mime or "unknown"
                mime = "image/png"
                extension = ".png"
            else:
                default_ext = ".mp3" if expect == "audio" else ".mp4"
                extension = (
                    Path(remote).suffix.lower()
                    or mimetypes.guess_extension(mime)
                    or default_ext
                )
                if extension == ".jpeg":
                    extension = ".jpg"
            if expect == "image" and not data.startswith(PNG_MAGIC):
                raise MuseGenerationError("PNG 交付校验失败：文件头不是 PNG magic")
            os.makedirs(self.cfg.media_dir, exist_ok=True)
            filename = uuid.uuid4().hex + extension
            destination = os.path.join(self.cfg.media_dir, filename)
            with open(destination, "wb") as handle:
                handle.write(data)
            if on_progress:
                on_progress(100)
            out = {
                "path": destination,
                "filename": filename,
                "size": len(data),
                "ext": extension,
                "mime": mime or mimetypes.guess_type(filename)[0] or "",
                "kind": expect,
                "via": "protocol.chat.stream+fs.read",
                "download_via": result.get("download_via") or "protocol.noise.fs.read",
                "w": resource.get("width"),
                "h": resource.get("height"),
                "sha256": hashlib.sha256(data).hexdigest(),
                "timings_ms": timing_deltas(marks),
                "timeline": result.get("timeline") or timeline,
                "node_id": result.get("node_id"),
                "marker": result.get("marker") or marker,
            }
            if converted_from:
                out["converted_from"] = converted_from
                out["source_mime"] = converted_from
            return out

