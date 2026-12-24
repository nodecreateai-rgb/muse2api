"""Public OpenAI-compatible /v1 routes (models, chat, images, videos, media)."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse

from app.auth_admin import get_session_user
from app.auth_api import (
    extract_api_key,
    extract_bearer,
    maybe_check_model,
    openai_http_error,
    require_bearer_key,
    source_for_request,
    validate_bearer_key_detailed,
)
from app.call_log import write_call_log
from app.config import get_settings
from app.media_rewrite import is_safe_media_name, request_public_base

router = APIRouter(prefix="/v1", tags=["v1"])
compat_root_router = APIRouter(tags=["v1-compat"])



def _map_engine_error(exc: Exception):
    from app.muse_engine.engine import MuseAuthError, MuseGenerationError, MuseProxyError
    from app.muse_engine.prompts import PromptError
    from app.muse_engine.service import EMPTY_POOL_MSG, SpeechValidationError

    msg = str(exc)
    if isinstance(exc, (PromptError, SpeechValidationError)):
        raise openai_http_error(400, msg, code="invalid_request") from exc
    if isinstance(exc, MuseAuthError):
        raise openai_http_error(401, msg, code="muse_auth_error") from exc
    if isinstance(exc, MuseGenerationError) and EMPTY_POOL_MSG[:8] in msg:
        raise openai_http_error(502, msg, code="empty_pool") from exc
    if isinstance(exc, MuseGenerationError) and "Idempotency-Key reused" in msg:
        raise openai_http_error(409, msg, code="idempotency_conflict") from exc
    if isinstance(exc, MuseGenerationError) and "queue is full" in msg.lower():
        raise openai_http_error(429, msg, code="queue_full") from exc
    if isinstance(exc, MuseGenerationError):
        from app.muse_engine.quota_http import looks_like_video_quota_exhausted_text

        if looks_like_video_quota_exhausted_text(msg):
            raise openai_http_error(429, msg, code="video_quota_exhausted") from exc
    if isinstance(exc, (MuseGenerationError, MuseProxyError)):
        raise openai_http_error(502, msg, code="muse_engine_error") from exc
    raise openai_http_error(502, msg, code="muse_engine_error") from exc


def _task_id_of(resp: Any) -> str | None:
    """queue_image_task returns a JSONResponse; videos return a dict."""
    if isinstance(resp, dict):
        tid = resp.get("id") or resp.get("task_id")
        return str(tid) if tid else None
    body = getattr(resp, "body", None)
    if body:
        try:
            data = json.loads(body)
            tid = data.get("id") or data.get("task_id")
            return str(tid) if tid else None
        except Exception:
            return None
    return None


_GENERIC_UPLOAD_MIMES = frozenset(
    {
        "application/octet-stream",
        "binary/octet-stream",
        "image/jpg",
        "audio/mp3",
        "audio/x-wav",
        "audio/wave",
        "audio/x-m4a",
        "audio/m4a",
        "audio/x-flac",
        "audio/x-aac",
        "video/x-m4v",
    }
)


def _collect_media_refs(body: dict[str, Any], *, include_frames: bool = False) -> list[str]:
    from app.muse_engine.prompts import reference_list

    images = body.get("images") if body.get("images") is not None else body.get("image_urls")
    if include_frames and images is None:
        frames = [
            v
            for v in (body.get("first_frame_image"), body.get("last_frame_image"))
            if v is not None and v != ""
        ]
        if frames:
            images = frames
    videos = body.get("videos")
    if videos is None and (body.get("video") is not None or body.get("video_url") is not None):
        v = body.get("video") if body.get("video") is not None else body.get("video_url")
        videos = v if isinstance(v, list) else [v]
    audios = body.get("audios")
    if audios is None and (body.get("audio") is not None or body.get("audio_url") is not None):
        # Ignore boolean `audio` flag (used for enabling native sound on video generation).
        a = body.get("audio") if body.get("audio") is not None else body.get("audio_url")
        if not isinstance(a, bool):
            audios = a if isinstance(a, list) else [a]
    extra = {
        "videos": videos,
        "audios": audios,
        "files": body.get("files"),
    }
    return reference_list(
        images,
        [
            body.get("input_reference"),
            body.get("reference_image"),
            body.get("image_url"),
            body.get("image"),
        ],
        "images",
        extra,
    )


def _collect_image_refs(body: dict[str, Any]) -> list[str]:
    return _collect_media_refs(body, include_frames=False)


def _collect_video_refs(body: dict[str, Any]) -> list[str]:
    return _collect_media_refs(body, include_frames=True)


async def _parse_media_request(
    request: Request,
    *,
    default_model: str,
    default_prompt: str = "",
    include_frames: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    from app.muse_engine.engine import (
        MAX_REFERENCE_IMAGE_BYTES,
        MAX_REFERENCE_IMAGES,
        MAX_REFERENCE_TOTAL_BYTES,
        REFERENCE_MIME_EXT,
    )

    content_type = (request.headers.get("content-type") or "").lower()
    if "multipart/form-data" not in content_type:
        body = await request.json()
        if not isinstance(body, dict):
            raise openai_http_error(400, "invalid json body", code="invalid_request")
        out = dict(body)
        if not str(out.get("prompt") or "").strip() and default_prompt:
            out["prompt"] = default_prompt
        out["model"] = str(out.get("model") or default_model)
        return out, _collect_media_refs(out, include_frames=include_frames)

    form = await request.form(max_files=MAX_REFERENCE_IMAGES, max_fields=40)
    audio_flag: bool | None = None
    _bool_words_true = {"1", "true", "yes", "on"}
    _bool_words_false = {"0", "false", "no", "off"}
    for raw_audio in (form.getlist("audio") if hasattr(form, "getlist") else [form.get("audio")]):
        if isinstance(raw_audio, str) and raw_audio.strip():
            low_a = raw_audio.strip().lower()
            if low_a in _bool_words_true:
                audio_flag = True
            elif low_a in _bool_words_false:
                audio_flag = False
    out: dict[str, Any] = {
        "prompt": str(form.get("prompt") or default_prompt or ""),
        "model": str(form.get("model") or default_model),
        "size": form.get("size"),
        "aspect_ratio": form.get("aspect_ratio"),
        "resolution": form.get("resolution"),
        "quality": form.get("quality"),
        "video_mode": form.get("video_mode"),
        "previous_video_id": (
            form.get("previous_video_id")
            or form.get("parent_video_id")
            or form.get("source_video_id")
            or form.get("extend_from")
        ),
        "concat": any(
            str(form.get(k) or "").strip().lower() in ("1", "true", "yes", "on")
            for k in ("concat", "merge", "stitch")
        ),
        "audio": audio_flag,
        "negative_prompt": form.get("negative_prompt"),
        "response_format": str(form.get("response_format") or "url"),
        "extra": form.get("extra"),
        "async": str(form.get("async") or "").lower() in ("1", "true", "yes"),
    }
    if form.get("timeout") not in (None, ""):
        try:
            out["timeout"] = int(form.get("timeout"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            pass
    if form.get("duration") not in (None, ""):
        try:
            out["duration"] = int(form.get("duration"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            pass
    elif form.get("seconds") not in (None, ""):
        try:
            out["duration"] = int(form.get("seconds"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            pass

    fields = [
        (name, value)
        for name in ("image", "image[]", "images", "input_reference", "mask", "video", "video[]", "videos", "audio", "audio[]", "audios", "file", "file[]", "files")
        for value in (form.getlist(name) if hasattr(form, "getlist") else [form.get(name)])
        if value is not None
    ]
    if len(fields) > MAX_REFERENCE_IMAGES:
        raise openai_http_error(
            400, f"参考素材最多 {MAX_REFERENCE_IMAGES} 个（当前 {len(fields)} 个）", code="invalid_request"
        )
    refs_raw: list[str] = []
    total_bytes = 0
    mib = 1024 * 1024
    for index, (fname, val) in enumerate(fields):
        if hasattr(val, "read"):
            ref_mime = (getattr(val, "content_type", "") or "").split(";", 1)[0].strip().lower()
            if ref_mime and ref_mime not in REFERENCE_MIME_EXT and ref_mime not in _GENERIC_UPLOAD_MIMES:
                raise openai_http_error(
                    400, f"{fname}[{index}] 文件类型不受支持（{ref_mime}）", code="invalid_request"
                )
            data = await val.read(MAX_REFERENCE_IMAGE_BYTES + 1)
            if len(data) > MAX_REFERENCE_IMAGE_BYTES:
                raise openai_http_error(
                    400,
                    f"{fname}[{index}] 超过 {MAX_REFERENCE_IMAGE_BYTES // mib} MiB 限制",
                    code="invalid_request",
                )
            total_bytes += len(data)
            if total_bytes > MAX_REFERENCE_TOTAL_BYTES:
                raise openai_http_error(
                    400,
                    f"参考素材总大小超过 {MAX_REFERENCE_TOTAL_BYTES // mib} MiB 限制",
                    code="invalid_request",
                )
            mime_use = ref_mime or "application/octet-stream"
            refs_raw.append(f"data:{mime_use};base64,{base64.b64encode(data).decode('ascii')}")
        elif isinstance(val, str) and val.strip():
            if fname in ("audio", "audio[]", "audios") and val.strip().lower() in (_bool_words_true | _bool_words_false):
                continue
            refs_raw.append(val.strip())
    return out, refs_raw


def _compat_prompt_preview(body: Any) -> str | None:
    if not isinstance(body, dict):
        return None
    if isinstance(body.get("prompt"), str) and body["prompt"].strip():
        return body["prompt"].strip()[:160]
    msgs = body.get("messages")
    if isinstance(msgs, list) and msgs:
        last = msgs[-1]
        if isinstance(last, dict):
            c = last.get("content")
            if isinstance(c, str) and c.strip():
                return c.strip()[:160]
            if isinstance(c, list):
                texts = [str(p.get("text") or "") for p in c if isinstance(p, dict) and p.get("text")]
                if texts:
                    return " ".join(texts).strip()[:160]
    raw_in = body.get("input")
    if isinstance(raw_in, str) and raw_in.strip():
        return raw_in.strip()[:160]
    if isinstance(raw_in, list) and raw_in:
        for item in reversed(raw_in):
            if isinstance(item, dict) and isinstance(item.get("content"), str) and item["content"].strip():
                return item["content"].strip()[:160]
            if isinstance(item, dict) and isinstance(item.get("output"), str) and item["output"].strip():
                return item["output"].strip()[:160]
    return None


async def _run_text_compat_endpoint(
    request: Request,
    key: str,
    *,
    log_path: str,
    runner,
    anthropic_errors: bool = False,
):
    from app.muse_engine.engine import MuseAuthError, MuseGenerationError, MuseProxyError

    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        if anthropic_errors:
            raise HTTPException(
                status_code=400,
                detail={"type": "error", "error": {"type": "invalid_request_error", "message": "invalid json body"}},
            )
        raise openai_http_error(400, "invalid json body", code="invalid_request")

    t0 = time.time()
    prompt = _compat_prompt_preview(body)
    model = body.get("model")
    stream = bool(body.get("stream"))
    try:
        resp = await runner(body)
        write_call_log(
            path=log_path,
            method="POST",
            api_type="chat",
            model=model,
            stream=stream,
            status=200,
            latency_ms=int((time.time() - t0) * 1000),
            source=source_for_request(request),
            key=key,
            prompt_preview=prompt,
        )
        return resp
    except ValueError as exc:
        write_call_log(
            path=log_path,
            method="POST",
            api_type="chat",
            model=model,
            stream=stream,
            status=400,
            latency_ms=int((time.time() - t0) * 1000),
            source=source_for_request(request),
            key=key,
            error=str(exc),
            prompt_preview=prompt,
        )
        if anthropic_errors:
            raise HTTPException(
                status_code=400,
                detail={"type": "error", "error": {"type": "invalid_request_error", "message": str(exc)}},
            ) from exc
        raise openai_http_error(400, str(exc), code="invalid_request") from exc
    except (MuseGenerationError, MuseAuthError, MuseProxyError, Exception) as exc:
        write_call_log(
            path=log_path,
            method="POST",
            api_type="chat",
            model=model,
            stream=stream,
            status=502,
            latency_ms=int((time.time() - t0) * 1000),
            source=source_for_request(request),
            key=key,
            error=str(exc),
            prompt_preview=prompt,
        )
        if anthropic_errors:
            raise HTTPException(
                status_code=502,
                detail={"type": "error", "error": {"type": "api_error", "message": str(exc)}},
            ) from exc
        _map_engine_error(exc)


@compat_root_router.get("/models")
@router.get("/models")
async def list_models(
    request: Request,
    include_aliases: bool = Query(default=False),
    key: str = Depends(require_bearer_key),
):
    from app.muse_engine.service import local_models

    return local_models(include_aliases=include_aliases)


@compat_root_router.get("/models/{model_id:path}")
@router.get("/models/{model_id:path}")
async def get_model(
    model_id: str,
    request: Request,
    key: str = Depends(require_bearer_key),
):
    from app.muse_engine.model_aliases import model_card

    card = model_card(model_id)
    if card is not None:
        return card
    raise openai_http_error(404, "model not found", code="model_not_found")


@router.post("/chat/completions")
async def chat_completions(
    request: Request,
    key: str = Depends(require_bearer_key),
):
    from app.muse_engine.service import chat_completions as local_chat

    async def _run(body: dict[str, Any]):
        payload = dict(body)
        payload["_base_url"] = request_public_base(request)
        return await local_chat(payload)

    return await _run_text_compat_endpoint(
        request,
        key,
        log_path="/v1/chat/completions",
        runner=_run,
    )


@compat_root_router.post("/responses")
@router.post("/responses")
async def responses_create(
    request: Request,
    key: str = Depends(require_bearer_key),
):
    from app.muse_engine.service import responses_completions

    return await _run_text_compat_endpoint(
        request,
        key,
        log_path="/v1/responses",
        runner=responses_completions,
    )


@compat_root_router.post("/messages")
@router.post("/messages")
async def messages_create(
    request: Request,
    key: str = Depends(require_bearer_key),
):
    from app.muse_engine.service import anthropic_messages

    return await _run_text_compat_endpoint(
        request,
        key,
        log_path="/v1/messages",
        runner=anthropic_messages,
        anthropic_errors=True,
    )


@compat_root_router.post("/messages/count_tokens")
@router.post("/messages/count_tokens")
async def messages_count_tokens(
    request: Request,
    key: str = Depends(require_bearer_key),
):
    from app.compat_api import anthropic_count_tokens

    try:
        body = await request.json()
        return anthropic_count_tokens(body)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={"type": "error", "error": {"type": "invalid_request_error", "message": str(exc)}},
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail={"type": "error", "error": {"type": "invalid_request_error", "message": "bad body"}},
        ) from exc


@router.post("/images/generations")
async def images_generations(
    request: Request,
    key: str = Depends(require_bearer_key),
):
    from app.muse_engine.model_aliases import resolve_model
    from app.muse_engine.prompts import PromptError, build_image_prompt, reference_kinds
    from app.muse_engine.service import (
        image_response,
        prepare_reference_images,
        queue_image_task,
        run_generation,
    )

    body = await request.json()
    if not isinstance(body, dict):
        raise openai_http_error(400, "invalid json body", code="invalid_request")
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise openai_http_error(400, "prompt required", code="invalid_request")
    req_model = str(body.get("model") or "muse-image")
    resolved_model = resolve_model(req_model, default="muse-image")
    t0 = time.time()
    acc_label = ""
    _acc = None
    try:
        refs_raw = _collect_image_refs(body)
        refs = await asyncio.to_thread(prepare_reference_images, refs_raw)
        kinds = reference_kinds(refs)
        api_prompt = build_image_prompt(
            prompt,
            size=body.get("size"),
            aspect_ratio=body.get("aspect_ratio"),
            resolution=body.get("resolution"),
            quality=body.get("quality"),
            negative_prompt=body.get("negative_prompt"),
            extra=body.get("extra"),
            kinds=kinds,
            ref_count=len(refs),
        )
        timeout = body.get("timeout")
        async_mode = bool(body.get("async") or body.get("async_"))
        base_url = request_public_base(request)
        if async_mode:
            resp = queue_image_task(
                prompt=prompt,
                api_prompt=api_prompt,
                reference_images=refs,
                size=body.get("size"),
                response_format=body.get("response_format") or "url",
                timeout=int(timeout) if timeout else None,
                base_url=base_url,
            )
            write_call_log(
                path="/v1/images/generations",
                method="POST",
                api_type="image",
                model=resolved_model,
                status=202,
                latency_ms=int((time.time() - t0) * 1000),
                source=source_for_request(request),
                key=key,
                prompt_preview=prompt[:160],
            )
            return resp
        res, _acc = await asyncio.to_thread(
            run_generation,
            api_prompt,
            "image",
            int(timeout) if timeout else None,
            reference_images=refs,
        )
        acc_label = ""
        try:
            from app.pool import store as pool_store

            _row = pool_store.get(str(_acc)) or {}
            acc_label = _row.get("label") or ""
        except Exception:
            acc_label = ""
        out = image_response(
            prompt,
            res,
            size=body.get("size"),
            response_format=body.get("response_format") or "url",
            base_url=base_url,
        )
        media = [out["data"][0].get("url")] if out.get("data") else []
        write_call_log(
            path="/v1/images/generations",
            method="POST",
            api_type="image",
            model=resolved_model,
            status=200,
            latency_ms=int((time.time() - t0) * 1000),
            source=source_for_request(request),
            key=key,
            prompt_preview=prompt[:160],
            media_urls=media,
            account=acc_label,
            account_id=str(_acc) if _acc else None,
            log=res.get("_engine_log"),
            attempts=res.get("_engine_attempts"),
        )
        return out
    except PromptError as exc:
        raise openai_http_error(400, str(exc), code="invalid_request") from exc
    except Exception as exc:  # noqa: BLE001
        write_call_log(
            path="/v1/images/generations",
            method="POST",
            api_type="image",
            model=resolved_model,
            status=502,
            latency_ms=int((time.time() - t0) * 1000),
            source=source_for_request(request),
            key=key,
            error=str(exc),
            prompt_preview=prompt[:160],
        )
        _map_engine_error(exc)


@router.post("/images/edits")
async def images_edits(
    request: Request,
    key: str = Depends(require_bearer_key),
):
    from app.muse_engine.model_aliases import resolve_model
    from app.muse_engine.prompts import PromptError, build_image_prompt, reference_kinds
    from app.muse_engine.service import (
        image_response,
        prepare_reference_images,
        queue_image_task,
        run_generation,
    )

    t0 = time.time()
    prompt = ""
    model = "muse-image"
    try:
        parsed, refs_raw = await _parse_media_request(
            request,
            default_model="muse-image",
            default_prompt="参考此图片并进行生图创作",
            include_frames=False,
        )
        prompt = str(parsed.get("prompt") or "").strip()
        model = resolve_model(parsed.get("model"), default="muse-image")
        size = parsed.get("size")
        aspect_ratio = parsed.get("aspect_ratio")
        response_format = str(parsed.get("response_format") or "url")
        timeout = parsed.get("timeout")
        extra = parsed.get("extra")
        async_mode = bool(parsed.get("async") or parsed.get("async_"))

        if not prompt:
            raise openai_http_error(400, "prompt required", code="invalid_request")
        if not refs_raw:
            raise openai_http_error(400, "images/edits 需要参考图", code="invalid_request")

        refs = await asyncio.to_thread(prepare_reference_images, refs_raw)
        kinds = reference_kinds(refs)
        api_prompt = build_image_prompt(
            prompt,
            size=size,
            aspect_ratio=aspect_ratio,
            resolution=parsed.get("resolution"),
            quality=parsed.get("quality"),
            negative_prompt=parsed.get("negative_prompt"),
            extra=extra,
            kinds=kinds,
            ref_count=len(refs),
        )
        base_url = request_public_base(request)
        if async_mode:
            resp = queue_image_task(
                prompt=prompt,
                api_prompt=api_prompt,
                reference_images=refs,
                size=size,
                response_format=response_format,
                timeout=int(timeout) if timeout else None,
                base_url=base_url,
            )
            write_call_log(
                path="/v1/images/edits",
                method="POST",
                api_type="image",
                model=model,
                status=202,
                upstream_task_id=_task_id_of(resp),
                latency_ms=int((time.time() - t0) * 1000),
                source=source_for_request(request),
                key=key,
                prompt_preview=prompt[:160],
            )
            return resp
        res, _acc = await asyncio.to_thread(
            run_generation,
            api_prompt,
            "image",
            int(timeout) if timeout else None,
            reference_images=refs,
        )
        acc_label = ""
        try:
            from app.pool import store as pool_store

            _row = pool_store.get(str(_acc)) or {}
            acc_label = _row.get("label") or ""
        except Exception:
            acc_label = ""
        out = image_response(
            prompt, res, size=size, response_format=response_format, base_url=base_url
        )
        write_call_log(
            path="/v1/images/edits",
            method="POST",
            api_type="image",
            model=model,
            status=200,
            latency_ms=int((time.time() - t0) * 1000),
            source=source_for_request(request),
            key=key,
            prompt_preview=prompt[:160],
            media_urls=[out["data"][0].get("url")] if out.get("data") else [],
            account=acc_label,
            account_id=str(_acc) if _acc else None,
            log=res.get("_engine_log"),
            attempts=res.get("_engine_attempts"),
        )
        return out
    except PromptError as exc:
        raise openai_http_error(400, str(exc), code="invalid_request") from exc
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status_code", None):
            raise
        write_call_log(
            path="/v1/images/edits",
            method="POST",
            api_type="image",
            model=model,
            status=502,
            latency_ms=int((time.time() - t0) * 1000),
            source=source_for_request(request),
            key=key,
            error=str(exc),
            prompt_preview=(prompt or "")[:160],
        )
        _map_engine_error(exc)


@router.post("/images/tasks")
async def images_tasks_create(
    request: Request,
    key: str = Depends(require_bearer_key),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    from app.muse_engine.model_aliases import resolve_model
    from app.muse_engine.prompts import PromptError, build_image_prompt, reference_kinds
    from app.muse_engine.service import prepare_reference_images, queue_image_task

    body = await request.json()
    if not isinstance(body, dict):
        raise openai_http_error(400, "invalid json body", code="invalid_request")
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise openai_http_error(400, "prompt required", code="invalid_request")
    resolved_model = resolve_model(body.get("model"), default="muse-image")
    t0 = time.time()
    try:
        refs_raw = _collect_image_refs(body)
        refs = await asyncio.to_thread(prepare_reference_images, refs_raw)
        kinds = reference_kinds(refs)
        api_prompt = build_image_prompt(
            prompt,
            size=body.get("size"),
            aspect_ratio=body.get("aspect_ratio"),
            resolution=body.get("resolution"),
            quality=body.get("quality"),
            negative_prompt=body.get("negative_prompt"),
            extra=body.get("extra"),
            kinds=kinds,
            ref_count=len(refs),
        )
        resp = queue_image_task(
            prompt=prompt,
            api_prompt=api_prompt,
            reference_images=refs,
            size=body.get("size"),
            response_format=body.get("response_format") or "url",
            timeout=int(body["timeout"]) if body.get("timeout") else None,
            idempotency_key=idempotency_key,
            base_url=request_public_base(request),
        )
        write_call_log(
            path="/v1/images/tasks",
            method="POST",
            api_type="image",
            model=resolved_model,
            status=202,
            upstream_task_id=_task_id_of(resp),
            latency_ms=int((time.time() - t0) * 1000),
            source=source_for_request(request),
            key=key,
            prompt_preview=prompt[:160],
        )
        return resp
    except PromptError as exc:
        raise openai_http_error(400, str(exc), code="invalid_request") from exc
    except Exception as exc:  # noqa: BLE001
        write_call_log(
            path="/v1/images/tasks",
            method="POST",
            api_type="image",
            model=resolved_model,
            status=502,
            latency_ms=int((time.time() - t0) * 1000),
            source=source_for_request(request),
            key=key,
            error=str(exc),
            prompt_preview=prompt[:160],
        )
        _map_engine_error(exc)


@router.get("/images/tasks/{task_id}")
async def images_tasks_get(
    task_id: str,
    request: Request,
    key: str = Depends(require_bearer_key),
):
    from app.muse_engine.service import get_image_task_view

    out = get_image_task_view(task_id, base_url=request_public_base(request))
    if not out:
        raise openai_http_error(404, "image task 不存在", code="not_found")
    return out


def _extract_previous_video_id(parsed: dict[str, Any]) -> str:
    for key in ("previous_video_id", "parent_video_id", "source_video_id", "extend_from"):
        val = parsed.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


async def _handle_video_create(
    request: Request,
    key: str,
    *,
    forced_previous_video_id: str | None = None,
    log_path: str = "/v1/videos",
):
    from app.muse_engine.engine import MAX_REFERENCE_IMAGES
    from app.muse_engine.model_aliases import resolve_model
    from app.muse_engine.prompts import (
        PromptError,
        build_video_prompt,
        default_video_timeout,
        reference_kinds,
        videos_first,
    )
    from app.muse_engine.service import (
        engine_config,
        prepare_reference_images,
        queue_video_task,
        resolve_video_task_source,
    )
    from app.muse_engine.video_concat import parse_bool_flag, should_videos_first

    t0 = time.time()
    prompt = ""
    model = "muse-video"
    base_url = request_public_base(request)
    try:
        parsed, refs_raw = await _parse_media_request(
            request,
            default_model="muse-video",
            include_frames=True,
        )
        prompt = str(parsed.get("prompt") or "").strip()
        if not prompt:
            raise openai_http_error(400, "prompt required", code="invalid_request")
        model = resolve_model(parsed.get("model"), default="muse-video")
        video_mode = parsed.get("video_mode")
        prev_vid = (forced_previous_video_id or "").strip() or _extract_previous_video_id(parsed)
        concat = any(parse_bool_flag(parsed.get(k)) for k in ("concat", "merge", "stitch"))
        source_video_path: str | None = None
        source_video_url: str | None = None
        if prev_vid:
            try:
                src_info = await asyncio.to_thread(
                    resolve_video_task_source, prev_vid, base_url=base_url
                )
            except FileNotFoundError as exc:
                raise openai_http_error(404, str(exc), code="not_found") from exc
            source_video_path = src_info["path"]
            source_video_url = src_info["url"]
            if not video_mode:
                video_mode = "extend"
            if len(refs_raw) >= MAX_REFERENCE_IMAGES:
                raise PromptError(f"参考素材最多 {MAX_REFERENCE_IMAGES} 个")
            refs_raw = [src_info["data_uri"]] + [r for r in refs_raw if r != src_info["data_uri"]]

        refs = await asyncio.to_thread(prepare_reference_images, refs_raw) if refs_raw else []
        kinds = reference_kinds(refs)
        if should_videos_first(video_mode) and refs:
            refs, kinds = videos_first(refs, kinds)
        raw_audio = parsed.get("audio")
        audio_flag = raw_audio if isinstance(raw_audio, bool) else None
        raw_dur = parsed.get("duration") if parsed.get("duration") is not None else parsed.get("seconds")
        api_prompt = build_video_prompt(
            prompt,
            duration=raw_dur,
            size=parsed.get("size"),
            aspect_ratio=parsed.get("aspect_ratio"),
            resolution=parsed.get("resolution"),
            video_mode=video_mode,
            audio=audio_flag,
            negative_prompt=parsed.get("negative_prompt"),
            extra=parsed.get("extra"),
            kinds=kinds,
            ref_count=len(refs),
        )
        extra_kw: dict[str, Any] = {}
        if prev_vid:
            extra_kw["previous_video_id"] = prev_vid
        if source_video_path:
            extra_kw["source_video_path"] = source_video_path
        if source_video_url:
            extra_kw["source_video_url"] = source_video_url
        if video_mode:
            extra_kw["video_mode"] = str(video_mode)
        if concat:
            extra_kw["concat"] = True
        eff_timeout = (
            int(parsed["timeout"])
            if parsed.get("timeout")
            else default_video_timeout(raw_dur, engine_config().video_timeout)
        )
        out = queue_video_task(
            prompt=prompt,
            api_prompt=api_prompt,
            reference_images=refs,
            timeout=eff_timeout,
            base_url=base_url,
            **extra_kw,
        )
        write_call_log(
            path=log_path,
            method="POST",
            api_type="video",
            model=model,
            status=200,
            latency_ms=int((time.time() - t0) * 1000),
            source=source_for_request(request),
            key=key,
            prompt_preview=prompt[:160],
            upstream_task_id=out.get("id"),
        )
        return out
    except PromptError as exc:
        raise openai_http_error(400, str(exc), code="invalid_request") from exc
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status_code", None):
            raise
        write_call_log(
            path=log_path,
            method="POST",
            api_type="video",
            model=model,
            status=502,
            latency_ms=int((time.time() - t0) * 1000),
            source=source_for_request(request),
            key=key,
            error=str(exc),
            prompt_preview=(prompt or "")[:160],
        )
        _map_engine_error(exc)


@router.post("/videos")
@router.post("/videos/generations")
async def videos_create(
    request: Request,
    key: str = Depends(require_bearer_key),
):
    return await _handle_video_create(request, key, log_path="/v1/videos")


@router.post("/videos/{video_id}/extend")
@router.post("/videos/generations/{video_id}/extend")
async def videos_extend(
    video_id: str,
    request: Request,
    key: str = Depends(require_bearer_key),
):
    return await _handle_video_create(
        request,
        key,
        forced_previous_video_id=video_id,
        log_path=f"/v1/videos/{video_id}/extend",
    )


@router.get("/videos/{video_id}/content")
@router.head("/videos/{video_id}/content")
@router.get("/videos/generations/{video_id}/content")
@router.head("/videos/generations/{video_id}/content")
async def videos_content(
    video_id: str,
    request: Request,
    key: str = Depends(require_bearer_key),
):
    from app.muse_engine import tasks as task_store
    from app.muse_engine.service import media_path

    task = task_store.get_task(video_id)
    if not task:
        raise openai_http_error(404, "task 不存在", code="not_found")
    if task.get("kind") and task.get("kind") != "video":
        raise openai_http_error(404, "该任务不是视频任务", code="not_found")
    res = task.get("result") if isinstance(task.get("result"), dict) else {}
    url = task.get("url") or res.get("url") or ""
    raw_name = res.get("filename") or Path(str(url).split("?", 1)[0]).name
    name = str(raw_name or "").strip()
    if not name or not is_safe_media_name(name):
        raise openai_http_error(404, "该任务还没有可用的视频文件", code="not_found")
    path = Path(media_path(name))
    if not path.is_file():
        raise openai_http_error(404, "文件不存在", code="not_found")
    return FileResponse(
        path,
        media_type="video/mp4",
        filename=name,
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/videos/{video_id}")
@router.get("/videos/generations/{video_id}")
async def videos_get(
    video_id: str,
    request: Request,
    key: str = Depends(require_bearer_key),
):
    from app.muse_engine.service import get_video_task_view

    out = get_video_task_view(video_id, base_url=request_public_base(request))
    if not out:
        raise openai_http_error(404, "task 不存在", code="not_found")
    return out


def _allowed_voice_languages() -> list[str]:
    from app.muse_engine.voices import normalize_voice_languages
    from app.runtime_settings import load_overrides

    cfg = load_overrides().get("voice_languages")
    if isinstance(cfg, dict) and cfg.get("enabled"):
        return normalize_voice_languages(cfg.get("languages") or [])
    return []


@router.get("/audio/voices")
@router.get("/voices")
async def audio_voices_list(
    request: Request,
    gender: str = "",
    accent: str = "",
    language: str = "",
    tone: str = "",
    q: str = "",
    key: str = Depends(require_bearer_key),
):
    from urllib.parse import quote

    from app.muse_engine.voice_speech import is_preview_cached
    from app.muse_engine.voices import (
        get_voice_language_code,
        get_voice_language_group,
        has_multiple_language_groups,
        list_voices,
    )

    request.state.charge_key = False
    allowed_langs = _allowed_voice_languages()
    voices = list_voices(
        gender=gender,
        accent=accent,
        language=language,
        tone=tone,
        q=q,
        allowed_languages=allowed_langs,
    )
    base = request_public_base(request).rstrip("/")
    enriched: list[dict[str, Any]] = []
    for v in voices:
        lang_code = get_voice_language_code(v)
        lang_group = get_voice_language_group(v)
        preview_url = f"{base}/v1/audio/voices/{v['id']}/preview"
        if has_multiple_language_groups(v["id"]):
            preview_url = f"{preview_url}?language={quote(lang_group)}"
        enriched.append(
            {
                "id": v["id"],
                "name": v["name"],
                "gender": v["gender"],
                "accent": v["accent"],
                "tone": v["tone"],
                "language": lang_code,
                "tts_lang": lang_code,
                "language_group": lang_group,
                "description": v.get("description", ""),
                "long_description": v.get("long_description", ""),
                "cached": is_preview_cached(v["id"], lang_group),
                "preview_url": preview_url,
            }
        )
    return {"object": "list", "total": len(enriched), "data": enriched}


@router.get("/audio/voices/{voice_id:path}/preview")
@router.get("/voices/{voice_id:path}/preview")
async def audio_voice_preview(
    voice_id: str,
    request: Request,
    response_format: str = "mp3",
    refresh: bool = False,
    language: str = "",
    key: str = Depends(require_bearer_key),
):
    from app.muse_engine.voice_speech import get_or_generate_preview
    from app.muse_engine.voices import (
        get_voice_language_group,
        is_voice_allowed,
        resolve_voice,
    )

    request.state.charge_key = False
    allowed_langs = _allowed_voice_languages()
    raw_voice = voice_id.strip()
    voice_info = resolve_voice(raw_voice, language=language, allowed_languages=allowed_langs)
    if not voice_info:
        raise openai_http_error(
            400,
            f"Voice '{raw_voice}' not found. See GET /v1/audio/voices for available voices.",
            code="invalid_request",
        )
    if allowed_langs and not is_voice_allowed(voice_info, allowed_langs):
        v_group = get_voice_language_group(voice_info)
        raise openai_http_error(
            400,
            f"Voice '{voice_info['name']}' ({voice_info['id']}) language group '{v_group}' is disabled.",
            code="invalid_request",
        )
    fmt = (response_format or "mp3").strip().lower()
    if fmt not in {"mp3", "url", "json"}:
        raise openai_http_error(
            400,
            f"Unsupported response_format '{response_format}'. Only 'mp3', 'url', and 'json' are supported.",
            code="invalid_request",
        )
    try:
        res = await asyncio.to_thread(get_or_generate_preview, voice_info, refresh=refresh)
    except Exception as exc:  # noqa: BLE001
        _map_engine_error(exc)

    if fmt in {"url", "json"}:
        base = request_public_base(request).rstrip("/")
        return {
            "voice_id": res["voice_id"],
            "voice_name": res["voice_name"],
            "language_group": res["language_group"],
            "sample_text": res["sample_text"],
            "cached": res["cached"],
            "url": f"{base}/v1/voice-previews/{res['filename']}",
            "bytes": res["bytes"],
        }

    return FileResponse(
        res["file_path"],
        media_type="audio/mpeg",
        filename=res["filename"],
        headers={
            "Cache-Control": "public, max-age=86400",
            "X-Voice-Preview-Cache": "HIT" if res["cached"] else "MISS",
        },
    )


@router.get("/voice-previews/{filename}")
async def serve_voice_preview(
    filename: str,
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="x-api-key"),
):
    from app.muse_engine.voice_speech import VOICE_PREVIEW_DIR

    settings = get_settings()
    if not is_safe_media_name(filename):
        raise openai_http_error(400, "非法文件名", code="invalid_media_name")
    if settings.media_auth_required:
        token = extract_api_key(authorization, x_api_key)
        if token:
            _, kind, row = validate_bearer_key_detailed(authorization, x_api_key)
            request.state.key_kind = kind
            request.state.key_id = int(row["id"]) if row else None
            request.state.key_row = row
            request.state.charge_key = False
        elif get_session_user(request) and settings.console_generate_enabled:
            request.state.charge_key = False
        else:
            raise openai_http_error(
                401,
                "Missing API key (Authorization: Bearer <key> or x-api-key)",
                code="missing_api_key",
            )
    path = VOICE_PREVIEW_DIR / filename
    if not path.is_file():
        raise openai_http_error(404, "Voice preview not found", code="not_found")
    return FileResponse(path, media_type="audio/mpeg", headers={"Cache-Control": "public, max-age=86400"})


@router.post("/audio/speech")
async def audio_speech_create(
    request: Request,
    key: str = Depends(require_bearer_key),
):
    from app.muse_engine.audio_format import AUDIO_MEDIA_TYPES
    from app.muse_engine.model_aliases import resolve_model
    from app.muse_engine.service import SpeechValidationError, media_url, synthesize_speech
    from app.pool import store as pool_store

    t0 = time.time()
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        raise openai_http_error(400, "invalid json body", code="invalid_request")

    raw_model = str(body.get("model") or "muse-tts").strip() or "muse-tts"
    maybe_check_model(request, raw_model)
    resolved_model = resolve_model(raw_model, default="muse-tts")
    if resolved_model != "muse-tts":
        raise openai_http_error(
            400, f"Model '{raw_model}' does not support speech synthesis", code="invalid_request"
        )

    text = str(body.get("input") or "").strip()
    fmt = str(body.get("response_format") or "mp3").strip().lower()
    speed_val: float | None = None
    if body.get("speed") is not None:
        try:
            speed_val = float(body["speed"])
        except (TypeError, ValueError) as exc:
            raise openai_http_error(400, "speed must be a number", code="invalid_request") from exc
    timeout_val: int | None = None
    if body.get("timeout") is not None:
        try:
            timeout_val = int(body["timeout"])
        except (TypeError, ValueError) as exc:
            raise openai_http_error(400, "timeout must be an integer", code="invalid_request") from exc

    normalize_val = True if body.get("normalize") is None else bool(body.get("normalize"))
    allowed_langs = _allowed_voice_languages()

    try:
        res = await synthesize_speech(
            text=text,
            voice=body.get("voice"),
            language=body.get("language"),
            instructions=body.get("instructions"),
            speed=speed_val,
            response_format=fmt,
            timeout=timeout_val,
            normalize=normalize_val,
            allowed_languages=allowed_langs,
        )
        base = request_public_base(request)
        m_url = media_url(res["filename"], base_url=base)
        acc_id = str(res.get("account_id") or "")
        acc_label = ""
        if acc_id:
            try:
                acc_label = str((pool_store.get(acc_id) or {}).get("label") or "")
            except Exception:
                acc_label = ""
        write_call_log(
            path="/v1/audio/speech",
            method="POST",
            api_type="audio",
            model=raw_model,
            status=200,
            latency_ms=int((time.time() - t0) * 1000),
            source=source_for_request(request),
            key=key,
            prompt_preview=text[:160],
            media_urls=[m_url],
            account=acc_label,
            account_id=acc_id or None,
            log=res.get("log"),
            attempts=res.get("attempts"),
        )
        if fmt in {"url", "json"}:
            return {
                "created": int(time.time()),
                "model": raw_model,
                "voice": res["voice_id"],
                "voice_name": res["voice_name"],
                "url": m_url,
                "kind": "audio",
                "bytes": res["bytes"],
            }
        return FileResponse(
            res["file_path"],
            media_type=AUDIO_MEDIA_TYPES.get(fmt, "application/octet-stream"),
            filename=res["filename"],
            headers={
                "Cache-Control": "public, max-age=86400",
                "X-Muse-Media-Url": m_url,
                "X-Audio-Converted": "1" if res.get("converted") else "0",
                "X-Audio-Normalized": "1" if res.get("normalized") else "0",
            },
        )
    except SpeechValidationError as exc:
        raise openai_http_error(400, str(exc), code="invalid_request") from exc
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status_code", None):
            raise
        write_call_log(
            path="/v1/audio/speech",
            method="POST",
            api_type="audio",
            model=raw_model,
            status=502,
            latency_ms=int((time.time() - t0) * 1000),
            source=source_for_request(request),
            key=key,
            error=str(exc),
            prompt_preview=text[:160],
        )
        _map_engine_error(exc)


@router.get("/media/{name}")
async def get_media(
    name: str,
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="x-api-key"),
):
    settings = get_settings()
    if not is_safe_media_name(name):
        raise openai_http_error(400, "非法文件名", code="invalid_media_name")

    key: str | None = None
    source = "external"
    if settings.media_auth_required:
        token = extract_api_key(authorization, x_api_key)
        if token:
            key, kind, row = validate_bearer_key_detailed(authorization, x_api_key)
            request.state.key_kind = kind
            request.state.key_id = int(row["id"]) if row else None
            request.state.key_row = row
            request.state.charge_key = False
            source = "admin_console" if kind == "console" else "external"
        elif get_session_user(request) and settings.console_generate_enabled:
            request.state.key_kind = "console"
            source = "admin_console"
            key = None
        else:
            raise openai_http_error(
                401,
                "Missing API key (Authorization: Bearer <key> or x-api-key)",
                code="missing_api_key",
            )
    else:
        key = extract_api_key(authorization, x_api_key)

    from app.muse_engine.service import media_path

    path = Path(media_path(name))
    if path.is_file():
        suffix = path.suffix.lower()
        media_types = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
            ".gif": "image/gif",
            ".mp4": "video/mp4",
            ".webm": "video/webm",
            ".mp3": "audio/mpeg",
            ".wav": "audio/wav",
            ".opus": "audio/opus",
            ".flac": "audio/flac",
            ".aac": "audio/aac",
            ".ogg": "audio/ogg",
            ".m4a": "audio/mp4",
            ".pcm": "audio/pcm",
        }
        return FileResponse(path, media_type=media_types.get(suffix))
    raise openai_http_error(404, "media not found", code="not_found")
