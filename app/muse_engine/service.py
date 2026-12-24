"""Process-wide MuseEngine singleton + OpenAI chat adapter."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import mimetypes
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, AsyncIterator, Iterator

from app.muse_engine.config import EngineConfig, load_engine_config
from app.muse_engine.engine import (
    MuseAuthError,
    MuseCheckpointError,
    MuseEngine,
    MuseGenerationError,
    MuseProxyError,
)
from app.pool import store as pool_store

logger = logging.getLogger("muse-proxy.muse_engine")


def _account_slot(account_id: str | None) -> str:
    """Anonymous stable slot label (A/B/C…) — never the raw account id."""
    if not account_id:
        return "?"
    try:
        rows = pool_store.list_raw()
        ids = sorted(str(r.get("id") or "") for r in rows if r.get("id"))
        if account_id in ids:
            return chr(ord("A") + (ids.index(account_id) % 26))
    except Exception:
        pass
    return chr(ord("A") + (abs(hash(account_id)) % 26))


def _new_request_timing() -> dict[str, Any]:
    return {
        "request_id": uuid.uuid4().hex[:12],
        "account_slot": None,
        "reuse": False,
        "lock_wait_ms": None,
        "pick_ms": None,
        "renew_ms": None,
        "renew_skipped": False,
        "bootstrap_ms": None,
        "first_delta_ms": None,
        "done_ms": None,
        "total_ms": None,
        "unattributed_ms": None,
    }


def _finalize_timing(timing: dict[str, Any], t0: float) -> dict[str, Any]:
    timing["total_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    known = 0.0
    for key in ("lock_wait_ms", "pick_ms", "renew_ms", "bootstrap_ms"):
        val = timing.get(key)
        if isinstance(val, (int, float)):
            known += float(val)
    done = timing.get("done_ms")
    if isinstance(done, (int, float)):
        pre = 0.0
        for key in ("lock_wait_ms", "pick_ms", "renew_ms", "bootstrap_ms"):
            val = timing.get(key)
            if isinstance(val, (int, float)):
                pre += float(val)
        timing["generation_ms"] = round(max(0.0, float(done) - pre), 1)
        known += float(timing["generation_ms"])
    timing["unattributed_ms"] = round(max(0.0, float(timing["total_ms"]) - known), 1)
    return timing

_engine: Any = None
_protocol_engine: Any = None
_cfg: EngineConfig | None = None
_lock = threading.Lock()
_gen_sem: asyncio.Semaphore | None = None
_sticky_id: str | None = None
_RELOGIN_LOCKS: dict[str, threading.Lock] = {}
_RELOGIN_LOCKS_GUARD = threading.Lock()
_LAST_RELOGIN_OK: dict[str, float] = {}


def _get_relogin_lock(aid: str) -> threading.Lock:
    with _RELOGIN_LOCKS_GUARD:
        lock = _RELOGIN_LOCKS.get(aid)
        if lock is None:
            lock = threading.Lock()
            _RELOGIN_LOCKS[aid] = lock
        return lock


def _drop_protocol_worker_safe(aid: str) -> None:
    try:
        from app.muse_engine.protocol_pool import drop_worker

        drop_worker(aid)
    except Exception:
        pass


def _run_coro_sync(coro_fn):
    """Run an async coroutine function whether or not an event loop is already active."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro_fn())

    box: dict[str, Any] = {}

    def _runner() -> None:
        try:
            box["res"] = asyncio.run(coro_fn())
        except BaseException as exc:  # noqa: BLE001
            box["err"] = exc

    th = threading.Thread(target=_runner, daemon=True)
    th.start()
    th.join()
    if "err" in box:
        raise box["err"]
    return box.get("res")


def _proxy_dict_to_url(proxy: dict | None) -> str:
    if not proxy:
        return ""
    from urllib.parse import quote, urlsplit, urlunsplit
    from app.muse_engine.browser_proxy import normalize_proxy_dict

    norm = normalize_proxy_dict(proxy)
    if not norm or not norm.get("server"):
        return ""
    parts = urlsplit(norm["server"])
    user = norm.get("username")
    pwd = norm.get("password")
    if user is None and pwd is None:
        return norm["server"]
    auth = quote(str(user or ""), safe="") + ":" + quote(str(pwd or ""), safe="")
    return urlunsplit((parts.scheme, f"{auth}@{parts.netloc}", "", "", ""))

EMPTY_POOL_MSG = (
    "号池无可用账号（需 enabled + hatch_sess）。"
    "请到管理台「号池」页导入 Cookie（至少含 hatch_sess），"
    "或通过「导号/补号」入池后再试。"
)


def engine_config() -> EngineConfig:
    global _cfg
    if _cfg is None:
        _cfg = load_engine_config()
    return _cfg


def engine_backend() -> str:
    from app.config import get_settings

    value = str(getattr(get_settings(), "engine_backend", "local") or "local").strip().lower()
    # local is retained as the backward-compatible CDP spelling.
    return "cdp" if value == "local" else value


def get_engine() -> Any:
    global _engine, _protocol_engine
    backend = engine_backend()
    if backend not in ("cdp", "protocol"):
        raise MuseGenerationError(
            f"Unsupported ENGINE_BACKEND={backend!r}; use protocol or cdp"
        )
    with _lock:
        if backend == "protocol":
            if _protocol_engine is None:
                from app.muse_engine.protocol_engine import ProtocolEngine

                _protocol_engine = ProtocolEngine(engine_config())
                logger.info("muse_engine ready backend=protocol (Noise + chat.stream)")
            return _protocol_engine
        if _engine is None:
            cfg = engine_config()
            _engine = MuseEngine(cfg)
            logger.info("muse_engine ready backend=cdp chromium=%s cdp=%s", cfg.chromium, cfg.cdp_port)
        return _engine


def _gen_semaphore() -> asyncio.Semaphore:
    global _gen_sem
    limit = max(1, int(engine_config().max_concurrency))
    if _gen_sem is None or getattr(_gen_sem, "_muse_limit", None) != limit:
        _gen_sem = asyncio.Semaphore(limit)
        _gen_sem._muse_limit = limit  # type: ignore[attr-defined]
    return _gen_sem


def _account_proxy(acc: dict[str, Any]) -> dict | None:
    # Per-account proxy wins; otherwise retain the legacy global proxy pool.
    # Always normalize to server + separate username/password for HTTP and WS.
    from app.config import get_settings
    from app.muse_engine.browser_proxy import normalize_proxy_dict, parse_proxy_string
    from app.signup.protocol import expand_proxy_sid, parse_proxy_list

    row = pool_store.get(str(acc.get("id") or "")) or {}
    try:
        configured = json.loads(row["proxy_json"]) if row.get("proxy_json") else None
    except json.JSONDecodeError:
        configured = None
    if configured:
        try:
            return normalize_proxy_dict(configured)
        except ValueError as exc:
            raise MuseGenerationError(f"Invalid account proxy: {exc}") from None
    proxies = parse_proxy_list(get_settings().proxies)
    if not proxies:
        return None
    try:
        digest = int(hashlib.sha256(str(acc.get("id") or "").encode()).hexdigest()[:8], 16)
    except Exception:
        digest = 0
    expanded = expand_proxy_sid(proxies[digest % len(proxies)])
    try:
        return parse_proxy_string(expanded)
    except ValueError as exc:
        raise MuseGenerationError(f"Invalid pool proxy: {exc}") from None


def _pick(
    force_rotate: bool = False,
    exclude_ids: set[str] | None = None,
    channel: str = "",
) -> dict[str, Any]:
    global _sticky_id
    cfg = engine_config()
    cap = int(getattr(cfg, "acct_global_daily_cap", 0) or 0)
    if cap and pool_store.global_daily_used() >= cap:
        raise MuseGenerationError("全号每日上限已到（acct_global_daily_cap），请稍后再试")
    blocked = set(exclude_ids or set())

    # Protocol warm sticky: reuse live Noise worker for chat/image, but rotate video fairly across pool.
    if (
        engine_backend() == "protocol"
        and channel != "video"
        and _sticky_id
        and not force_rotate
        and _sticky_id not in blocked
    ):
        try:
            from app.muse_engine.protocol_pool import has_warm_worker

            if has_warm_worker(_sticky_id):
                warm = pool_store.get_public(_sticky_id, include_secrets=True)
                if (
                    warm
                    and warm.get("enabled", 1)
                    and warm.get("assigned") != 0
                    and not pool_store.is_quota_exhausted(warm.get("quota"))
                ):
                    cd = warm.get("cooldown_until")
                    if not (cd and int(cd) > int(time.time())):
                        _sticky_id = str(warm["id"])
                        return warm
        except Exception:
            pass

    # Prefer any already-warm idle worker for chat/image (video uses fair round-robin in pool_store).
    if engine_backend() == "protocol" and channel != "video" and not force_rotate:
        try:
            from app.muse_engine.protocol_pool import warm_account_ids

            for wid in warm_account_ids():
                if wid in blocked:
                    continue
                warm = pool_store.get_public(wid, include_secrets=True)
                if (
                    not warm
                    or not warm.get("enabled", 1)
                    or warm.get("assigned") == 0
                    or pool_store.is_quota_exhausted(warm.get("quota"))
                ):
                    continue
                cd = warm.get("cooldown_until")
                if cd and int(cd) > int(time.time()):
                    continue
                _sticky_id = str(warm["id"])
                return warm
        except Exception:
            pass

    acc = pool_store.pick_account(
        preferred_id=_sticky_id,
        force_rotate=force_rotate,
        exclude_ids=exclude_ids,
        min_interval_sec=int(getattr(cfg, "acct_min_interval_sec", 0) or 0),
        jitter_pct=int(getattr(cfg, "acct_interval_jitter_pct", 0) or 0),
        daily_quota=int(getattr(cfg, "acct_daily_quota", 0) or 0),
        channel=channel,
    )
    if not acc:
        if channel == "video":
            earliest = pool_store.earliest_video_cooldown(only_if_all_cooling=True)
            if earliest:
                mins = max(1, int((earliest - time.time() + 59) // 60))
                raise MuseGenerationError(
                    f"当前可用账号均已触发视频额度上限（7天/24h 滚动限制），最早约 {mins} 分钟后重试，或点「解冷却」/ 补充新账号"
                )
        raise MuseGenerationError(EMPTY_POOL_MSG)
    if channel != "video":
        _sticky_id = str(acc["id"])
    return acc


def _renew_session_with_proxy_fallback(
    aid: str,
    cookies: dict[str, str],
    expires: dict,
    *,
    proxy: dict | None,
    wake_vm: bool,
    require_assigned: bool = True,
) -> tuple[dict[str, Any], dict | None]:
    """Call renew_session_http; on proxy transport error, try one fresh pool proxy (never direct)."""
    try:
        res = MuseEngine.renew_session_http(
            cookies,
            expires,
            wake_vm=wake_vm,
            proxy=proxy,
            require_assigned=require_assigned,
        )
        return res, proxy
    except MuseProxyError as first_exc:
        if "407" in str(first_exc) or (proxy and (proxy.get("username") or proxy.get("password"))):
            raise
        fresh_server = _proxy_server_for(aid)
        cur_server = (proxy or {}).get("server") or ""
        if not fresh_server or fresh_server == cur_server:
            raise
        fresh_proxy = {"server": fresh_server}
        res = MuseEngine.renew_session_http(
            cookies,
            expires,
            wake_vm=wake_vm,
            proxy=fresh_proxy,
            require_assigned=require_assigned,
        )
        try:
            pool_store.update(aid, proxy=fresh_proxy)
        except Exception:
            pass
        return res, fresh_proxy


def _renew_if_needed(
    acc: dict[str, Any], *, skip_http_if_warm: bool = False, allow_relogin: bool = True
) -> tuple[dict[str, str], dict]:
    aid = str(acc["id"])
    cookies = dict(acc.get("cookies") or {})
    expires = dict(acc.get("cookies_exp") or {})
    if not cookies:
        cookies, expires = pool_store.get_cookies(aid)
    if skip_http_if_warm and engine_backend() == "protocol":
        try:
            from app.muse_engine.protocol_pool import has_warm_worker

            if has_warm_worker(aid) and cookies:
                return cookies, expires
        except Exception:
            pass
    proxy = _account_proxy(acc)
    protocol_mode = engine_backend() == "protocol"
    try:
        if not cookies.get("hatch_sess"):
            raise MuseAuthError("missing_hatch_sess")
        result, proxy = _renew_session_with_proxy_fallback(
            aid,
            cookies,
            expires,
            proxy=proxy,
            wake_vm=not protocol_mode,
            require_assigned=True,
        )
    except MuseCheckpointError as cp_exc:
        _mark_checkpoint_invalid(
            aid,
            checkpoint_url=cp_exc.checkpoint_url,
            message=str(cp_exc),
            cookies=cookies,
            cookies_exp=expires,
        )
        raise
    except MuseAuthError as auth_exc:
        if not allow_relogin:
            pool_store.update(aid, ok=False, checked=True, last_error=str(auth_exc)[:300])
            raise
        try:
            relogged = relogin_account(aid, force=True, verify_session=True)
        except MuseCheckpointError as cp_exc:
            _mark_checkpoint_invalid(
                aid,
                checkpoint_url=cp_exc.checkpoint_url,
                message=str(cp_exc),
            )
            raise
        except Exception as relog_exc:
            pool_store.update(aid, ok=False, checked=True, last_error=str(relog_exc)[:300])
            raise
        new_cookies, new_exp = pool_store.get_cookies(aid)
        if relogged.get("checkpoint_required"):
            cp_msg = relogged.get("error") or relogged.get("message") or "账号触发 Meta 安全检查点"
            raise MuseCheckpointError(cp_msg, checkpoint_url=str(relogged.get("checkpoint_url") or ""))
        if not relogged.get("assigned"):
            raise MuseGenerationError(
                relogged.get("message") or "自动重登成功，但工作区暂未分配"
            )
        if protocol_mode and isinstance(relogged.get("session"), dict):
            try:
                from app.muse_engine.protocol_client import HatchProtocolClient

                HatchProtocolClient.remember_session(new_cookies, relogged["session"], proxy=_account_proxy(acc))
            except Exception:
                pass
        return new_cookies, new_exp
    new_cookies = result.get("cookies") or cookies
    new_exp = result.get("cookies_exp") or result.get("expires") or expires
    if result.get("checkpoint_required"):
        cp_msg = _mark_checkpoint_invalid(
            aid,
            checkpoint_url=str(result.get("checkpoint_url") or ""),
            message=str(result.get("error") or result.get("message") or ""),
            cookies=new_cookies,
            cookies_exp=new_exp,
        )
        raise MuseCheckpointError(cp_msg, checkpoint_url=str(result.get("checkpoint_url") or ""))
    pool_store.apply_session_renewal(
        aid, new_cookies, new_exp, ok=True,
        assigned=bool(result.get("assigned")),
    )
    if not result.get("assigned"):
        raise MuseGenerationError(
            result.get("message") or "登录态有效，但工作区尚未分配（等 VM 供货）"
        )
    if protocol_mode and isinstance(result.get("session"), dict):
        try:
            from app.muse_engine.protocol_client import HatchProtocolClient

            HatchProtocolClient.remember_session(new_cookies, result["session"], proxy=proxy)
        except Exception:
            pass
    return new_cookies, new_exp


def _messages_to_prompt(body: dict[str, Any]) -> str:
    if body.get("prompt"):
        return str(body["prompt"])
    msgs = body.get("messages") or []
    parts: list[str] = []
    for m in msgs:
        if not isinstance(m, dict):
            continue
        role = m.get("role") or "user"
        content = m.get("content")
        if isinstance(content, list):
            texts = []
            for c in content:
                if isinstance(c, dict) and c.get("type") in ("text", "input_text", "output_text"):
                    texts.append(str(c.get("text") or ""))
                elif isinstance(c, dict) and c.get("type") in ("image_url", "input_image"):
                    texts.append("[图片]")
                elif isinstance(c, str):
                    texts.append(c)
            content = "\n".join(t for t in texts if t)
        tool_calls = m.get("tool_calls")
        if isinstance(tool_calls, list) and tool_calls:
            calls_desc = []
            for tc in tool_calls:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                calls_desc.append(f"[tool_call {fn.get('name', '')}({fn.get('arguments', '{}')})]")
            tc_text = "\n".join(calls_desc)
            content = f"{content}\n{tc_text}".strip() if content else tc_text
        if role == "tool" and m.get("tool_call_id") and content:
            content = f"[tool_result {m['tool_call_id']}]: {content}"
        if content:
            parts.append(f"{role}: {content}" if role != "user" else str(content))
    return "\n\n".join(parts).strip() or "hi"


def _extract_chat_media_inputs(body: dict[str, Any]) -> tuple[str, list[str]]:
    """Extract clean prompt text + ordered reference media URLs from chat messages/body."""
    from app.muse_engine.prompts import _image_value, reference_list

    refs: list[str] = reference_list(
        body.get("images") if body.get("images") is not None else body.get("image_urls"),
        [body.get("input_reference"), body.get("reference_image"), body.get("image_url"), body.get("image")],
        "images",
        {k: body.get(k) for k in ("videos", "audios", "files")},
    )
    text_parts: list[str] = []
    msg_refs: list[str] = []
    if body.get("prompt"):
        text_parts.append(str(body["prompt"]).strip())
    else:
        for m in body.get("messages") or []:
            if not isinstance(m, dict):
                continue
            role = str(m.get("role") or "user").strip().lower()
            content = m.get("content")
            msg_texts: list[str] = []
            if isinstance(content, list):
                for c in content:
                    if isinstance(c, dict):
                        t = c.get("type")
                        if t in (None, "text", "input_text", "output_text") and c.get("text"):
                            msg_texts.append(str(c["text"]).strip())
                        elif t in ("image_url", "input_image", "video_url", "audio_url", "file_url"):
                            ref = _image_value(c)
                            if ref:
                                msg_refs.append(ref)
                    elif isinstance(c, str) and c.strip():
                        msg_texts.append(c.strip())
            elif isinstance(content, str) and content.strip():
                msg_texts.append(content.strip())
            joined = "\n".join(t for t in msg_texts if t)
            if joined and role in ("user", "system", "developer"):
                text_parts.append(joined)
    if msg_refs:
        from app.muse_engine.engine import MAX_REFERENCE_IMAGES
        from app.muse_engine.prompts import PromptError

        all_refs = refs + msg_refs
        if len(all_refs) > MAX_REFERENCE_IMAGES:
            raise PromptError(f"参考素材最多 {MAX_REFERENCE_IMAGES} 个（当前 {len(all_refs)} 个）")
        refs = all_refs
    prompt_text = "\n".join(t for t in text_parts if t).strip() or "根据参考素材创作"
    return prompt_text, refs


def _note_account_failure(acc_id: str, exc: Exception, *, expect: str = "") -> None:
    """Apply quota-exhaustion, video-only cooldown, and 403/408 cooldowns."""
    if not acc_id:
        return
    msg_l = str(exc)
    cfg2 = engine_config()
    try:
        from app.muse_engine.quota_http import (
            is_weekly_video_quota_text,
            looks_like_quota_exhausted_text,
            looks_like_video_quota_exhausted_text,
        )

        if expect == "video" and looks_like_video_quota_exhausted_text(msg_l):
            raw_min = str(os.environ.get("VIDEO_QUOTA_COOLDOWN_MIN") or "").strip()
            fixed_min = int(raw_min) if raw_min.isdigit() and int(raw_min) > 0 else None
            mode = "weekly" if is_weekly_video_quota_text(msg_l) else "quota"
            pool_store.mark_video_cooldown(acc_id, msg_l, minutes=fixed_min, mode=mode)
            return
        if looks_like_quota_exhausted_text(msg_l):
            pool_store.mark_quota_exhausted(acc_id, msg_l)
            return
        if "403" in msg_l:
            pool_store.note_cooldown(
                acc_id, int(getattr(cfg2, "acct_403_stop_hours", 24)) * 60
            )
        elif "408" in msg_l:
            pool_store.note_cooldown(
                acc_id,
                int(getattr(cfg2, "acct_408_cooldown_min", 3)),
                streak=True,
                disable_at=int(getattr(cfg2, "acct_408_disable_streak", 3)),
                cap_min=int(getattr(cfg2, "acct_cooldown_cap_min", 30)),
            )
    except Exception:
        pass


def _sync_chat_stream(
    prompt: str,
    *,
    timeout: int | None = None,
    timing: dict[str, Any] | None = None,
) -> Iterator[str]:
    engine = get_engine()
    engine.start()
    last_err: Exception | None = None
    cfg2 = engine_config()
    max_attempts = max(2, min(int(getattr(cfg2, "acct_rotate_attempts", 5) or 5), 8))
    tried_ids: set[str] = set()
    relogged_ids: set[str] = set()
    pending_retry_acc: dict[str, Any] | None = None
    skipped_renew_id: str | None = None
    retried_skipped_renew = False
    timing = timing if timing is not None else _new_request_timing()
    t0 = time.perf_counter()
    for attempt in range(max_attempts + 2):
        acc: dict[str, Any] = {}
        try:
            if pending_retry_acc is not None:
                acc = pending_retry_acc
                pending_retry_acc = None
                timing["pick_ms"] = 0.0
            else:
                if len(tried_ids) >= max_attempts:
                    break
                t_pick = time.perf_counter()
                acc = _pick(force_rotate=attempt > 0, exclude_ids=set(tried_ids))
                timing["pick_ms"] = round((time.perf_counter() - t_pick) * 1000, 1)
            aid = str(acc.get("id") or "")
            tried_ids.add(aid)
            timing["account_slot"] = _account_slot(aid)
            warm = False
            if engine_backend() == "protocol":
                try:
                    from app.muse_engine.protocol_pool import has_warm_worker
                    warm = has_warm_worker(aid)
                except Exception:
                    warm = False
            timing["reuse"] = bool(warm)
            t_renew = time.perf_counter()
            cookies, expires = _renew_if_needed(
                acc, skip_http_if_warm=warm, allow_relogin=aid not in relogged_ids
            )
            timing["renew_ms"] = round((time.perf_counter() - t_renew) * 1000, 1)
            timing["renew_skipped"] = bool(warm and timing["renew_ms"] < 50)
            timeline: list[dict[str, Any]] = []
            first_delta_set = False
            for delta in engine.chat_stream(
                cookies,
                prompt,
                expires,
                timeout=timeout,
                account_id=aid,
                timeline=timeline,
                **({"proxy": _account_proxy(acc)} if engine_backend() == "protocol" else {}),
            ):
                if not first_delta_set and delta:
                    timing["first_delta_ms"] = round((time.perf_counter() - t0) * 1000, 1)
                    first_delta_set = True
                yield delta
            timing["done_ms"] = round((time.perf_counter() - t0) * 1000, 1)
            for item in timeline:
                if isinstance(item, dict) and item.get("timings_ms"):
                    tm = item["timings_ms"]
                    if tm.get("reuse"):
                        timing["reuse"] = True
                    if "bootstrap_ms" in tm:
                        timing["bootstrap_ms"] = tm.get("bootstrap_ms")
                    if "lock_wait_ms" in tm:
                        timing["lock_wait_ms"] = tm.get("lock_wait_ms")
                    break
            _finalize_timing(timing, t0)
            pool_store.note_use(aid)
            pool_store.reset_408(aid)
            return
        except (MuseAuthError, MuseProxyError, MuseGenerationError) as exc:
            if not acc and last_err is not None and str(exc) == EMPTY_POOL_MSG:
                if skipped_renew_id and not retried_skipped_renew:
                    # Only one account existed and it skipped HTTP renewal on warm check;
                    # allow one full HTTP renewal retry before giving up.
                    pending_retry_acc = pool_store.get_public(skipped_renew_id, include_secrets=True)
                    tried_ids.discard(skipped_renew_id)
                    skipped_renew_id = None
                    retried_skipped_renew = True
                    continue
                break
            last_err = exc
            aid_fail = str(acc.get("id") or "")
            if isinstance(exc, MuseAuthError) and aid_fail and aid_fail not in relogged_ids:
                relogged_ids.add(aid_fail)
                _drop_protocol_worker_safe(aid_fail)
                try:
                    relog_res = relogin_account(aid_fail, force=True, verify_session=True)
                    if relog_res.get("ok") and relog_res.get("assigned", True):
                        pending_retry_acc = pool_store.get_public(aid_fail, include_secrets=True)
                        tried_ids.discard(aid_fail)
                        continue
                    cp_msg = relog_res.get("error") or relog_res.get("message") or "账号工作区不可用"
                    last_err = (
                        MuseCheckpointError(cp_msg, checkpoint_url=str(relog_res.get("checkpoint_url") or ""))
                        if relog_res.get("checkpoint_required")
                        else MuseGenerationError(cp_msg)
                    )
                    continue
                except Exception as relog_exc:
                    if isinstance(relog_exc, (MuseAuthError, MuseProxyError, MuseGenerationError)):
                        last_err = relog_exc
                    pool_store.update(aid_fail, ok=False, checked=True, last_error=str(relog_exc)[:300])
            if aid_fail and timing.get("renew_skipped") and not retried_skipped_renew:
                skipped_renew_id = aid_fail
            _note_account_failure(aid_fail, exc)
            logger.warning("chat attempt %s failed: %s", attempt + 1, exc)
            continue
    _finalize_timing(timing, t0)
    raise last_err or MuseGenerationError("chat failed")


async def run_text_completion(
    prompt: str,
    *,
    timeout: int | None = None,
    timing: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Run a non-streaming chat completion under the generation concurrency semaphore."""
    timing = timing if timing is not None else _new_request_timing()
    sem = _gen_semaphore()
    await sem.acquire()
    try:
        def _run() -> str:
            return "".join(_sync_chat_stream(prompt, timeout=timeout, timing=timing))

        text = await asyncio.to_thread(_run)
        return text, timing
    finally:
        sem.release()


async def stream_text_sse(
    *,
    prompt: str,
    timeout: int | None,
    timing: dict[str, Any],
    on_start=None,
    on_delta,
    on_done,
    on_error,
) -> Any:
    """Shared concurrency-bounded SSE producer/consumer wrapper for chat/responses/messages."""
    from fastapi.responses import StreamingResponse

    sem = _gen_semaphore()
    await sem.acquire()
    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
    loop = asyncio.get_running_loop()

    def _producer() -> None:
        parts: list[str] = []
        try:
            for d in _sync_chat_stream(prompt, timeout=timeout, timing=timing):
                parts.append(d)
                loop.call_soon_threadsafe(queue.put_nowait, ("delta", d))
            loop.call_soon_threadsafe(queue.put_nowait, ("done", "".join(parts)))
        except Exception as exc:  # noqa: BLE001
            loop.call_soon_threadsafe(queue.put_nowait, ("error", str(exc)))

    threading.Thread(target=_producer, daemon=True).start()

    async def event_gen() -> AsyncIterator[bytes]:
        try:
            if on_start is not None:
                for frame in on_start():
                    yield frame
            while True:
                try:
                    kind, payload = await asyncio.wait_for(queue.get(), timeout=8.0)
                except asyncio.TimeoutError:
                    yield b": keep-alive\n\n"
                    continue
                if kind == "delta":
                    for frame in on_delta(str(payload)):
                        yield frame
                elif kind == "done":
                    for frame in on_done(str(payload), timing):
                        yield frame
                    break
                elif kind == "error":
                    for frame in on_error(str(payload)):
                        yield frame
                    break
        finally:
            sem.release()

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
            "X-Muse-Request-Id": str(timing.get("request_id") or ""),
        },
    )


def _parse_timeout(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def resolve_video_task_source(
    task_id: str,
    *,
    base_url: str | None = None,
) -> dict[str, Any]:
    """Resolve a completed local video task into a reference data URI + file path."""
    from app.media_rewrite import is_safe_media_name
    from app.muse_engine import tasks as task_store
    from app.muse_engine.engine import MAX_REFERENCE_IMAGE_BYTES
    from app.muse_engine.prompts import PromptError

    tid = (task_id or "").strip()
    if not tid:
        raise PromptError("previous_video_id 不能为空")
    task = task_store.get_task(tid)
    if not task:
        raise FileNotFoundError(f"源视频任务不存在: {tid}")
    if task.get("kind") and task.get("kind") != "video":
        raise PromptError(f"任务 {tid} 不是视频任务")
    status = str(task.get("status") or "").lower()
    if status not in ("completed", "succeeded", "success", "done"):
        raise PromptError(f"源视频任务 {tid} 尚未完成（当前状态：{status or 'unknown'}）")
    res = task.get("result") if isinstance(task.get("result"), dict) else {}
    raw_url = task.get("url") or res.get("url") or ""
    raw_name = res.get("filename") or Path(str(raw_url).split("?", 1)[0]).name
    name = str(raw_name or "").strip()
    if not name or not is_safe_media_name(name):
        raise FileNotFoundError(f"源视频任务 {tid} 没有可用的视频文件")
    path = Path(media_path(name))
    if not path.is_file():
        raise FileNotFoundError(f"源视频文件不存在: {name}")
    size = path.stat().st_size
    if size <= 0:
        raise FileNotFoundError(f"源视频文件为空: {name}")
    if size > MAX_REFERENCE_IMAGE_BYTES:
        raise PromptError(
            f"源视频超过 {MAX_REFERENCE_IMAGE_BYTES // (1024 * 1024)} MiB 参考素材限制"
        )
    mime = mimetypes.guess_type(name)[0] or "video/mp4"
    if not mime.startswith("video/"):
        mime = "video/mp4"
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    return {
        "task_id": tid,
        "filename": name,
        "path": str(path),
        "url": media_url(name, base_url=base_url),
        "mime": mime,
        "data_uri": f"data:{mime};base64,{b64}",
    }


def _apply_video_concat_result(
    res: dict[str, Any],
    *,
    source_video_path: str | None,
    reference_images: list[str],
    base_url: str | None,
    previous_video_id: str | None = None,
    source_url: str | None = None,
) -> dict[str, Any]:
    """Concatenate base video + newly generated clip via ffmpeg; preserve segment on failure."""
    from app.muse_engine.video_concat import concat_videos, materialize_data_uri_video

    seg_filename = str(res["filename"])
    seg_path = str(res.get("path") or media_path(seg_filename))
    seg_url = media_url(seg_filename, base_url=base_url)
    base_file = source_video_path if (source_video_path and os.path.isfile(source_video_path)) else None
    temp_base: str | None = None
    if not base_file:
        first_vid = next((r for r in reference_images if r.startswith("data:video/")), None)
        if first_vid:
            temp_base = materialize_data_uri_video(first_vid, os.path.dirname(seg_path) or engine_config().media_dir)
            base_file = temp_base
    if not base_file:
        return {
            "url": seg_url,
            "filename": seg_filename,
            "bytes": res.get("size"),
            "kind": res.get("kind"),
            "path": seg_path,
            "concatenated": False,
            "concat_error": "未找到可用于拼接的源视频",
            "segment_url": seg_url,
            "segment_filename": seg_filename,
            "source_video_id": previous_video_id,
            "source_url": source_url,
        }
    merged_name = f"vid_ext_{uuid.uuid4().hex[:12]}.mp4"
    merged_path = media_path(merged_name)
    try:
        info = concat_videos(base_file, seg_path, merged_path)
        merged_url = media_url(merged_name, base_url=base_url)
        return {
            "url": merged_url,
            "filename": merged_name,
            "bytes": info.get("size"),
            "kind": "video",
            "path": merged_path,
            "concatenated": True,
            "concat_mode": info.get("mode"),
            "duration_sec": info.get("duration"),
            "width": info.get("width"),
            "height": info.get("height"),
            "segment_url": seg_url,
            "segment_filename": seg_filename,
            "source_video_id": previous_video_id,
            "source_url": source_url,
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("video concat failed, falling back to segment: %s", exc)
        return {
            "url": seg_url,
            "filename": seg_filename,
            "bytes": res.get("size"),
            "kind": res.get("kind"),
            "path": seg_path,
            "concatenated": False,
            "concat_error": str(exc),
            "segment_url": seg_url,
            "segment_filename": seg_filename,
            "source_video_id": previous_video_id,
            "source_url": source_url,
        }
    finally:
        if temp_base:
            try:
                os.unlink(temp_base)
            except OSError:
                pass


async def _chat_media_completion(
    body: dict[str, Any],
    *,
    resolved_model: str,
    response_model: str,
    timeout: int | None,
    stream: bool,
) -> Any:
    from fastapi.responses import StreamingResponse

    from app.muse_engine.engine import MAX_REFERENCE_IMAGES
    from app.muse_engine.prompts import (
        PromptError,
        build_image_prompt,
        build_video_prompt,
        default_video_timeout,
        reference_kinds,
        videos_first,
    )
    from app.muse_engine.video_concat import parse_bool_flag, should_videos_first

    prompt_text, raw_refs = _extract_chat_media_inputs(body)
    expect = "video" if resolved_model == "muse-video" else "image"
    base_url = body.get("_base_url")
    prev_vid = ""
    source_video_path: str | None = None
    source_video_url: str | None = None
    do_concat = False
    v_mode = body.get("video_mode")
    if expect == "video":
        for k in ("previous_video_id", "parent_video_id", "source_video_id", "extend_from"):
            val = body.get(k)
            if isinstance(val, str) and val.strip():
                prev_vid = val.strip()
                break
        if prev_vid:
            src_info = resolve_video_task_source(prev_vid, base_url=base_url)
            source_video_path = src_info["path"]
            source_video_url = src_info["url"]
            if not v_mode:
                v_mode = "extend"
            if len(raw_refs) >= MAX_REFERENCE_IMAGES:
                raise PromptError(f"参考素材最多 {MAX_REFERENCE_IMAGES} 个")
            raw_refs = [src_info["data_uri"]] + [r for r in raw_refs if r != src_info["data_uri"]]
        do_concat = any(parse_bool_flag(body.get(k)) for k in ("concat", "merge", "stitch"))

    refs = await asyncio.to_thread(prepare_reference_images, raw_refs) if raw_refs else []
    kinds = reference_kinds(refs)
    if expect == "video":
        if should_videos_first(v_mode) and refs:
            refs, kinds = videos_first(refs, kinds)
        aud_val = body.get("audio")
        audio_flag = aud_val if isinstance(aud_val, bool) else None
        raw_dur = body.get("duration") if body.get("duration") is not None else body.get("seconds")
        req_dur = _parse_timeout(raw_dur)
        api_prompt = build_video_prompt(
            prompt_text,
            duration=req_dur,
            size=body.get("size"),
            aspect_ratio=body.get("aspect_ratio"),
            resolution=body.get("resolution"),
            video_mode=v_mode,
            audio=audio_flag,
            negative_prompt=body.get("negative_prompt"),
            extra=body.get("extra"),
            kinds=kinds,
            ref_count=len(refs),
        )
        default_timeout = default_video_timeout(req_dur, engine_config().video_timeout)
    else:
        api_prompt = build_image_prompt(
            prompt_text,
            size=body.get("size"),
            aspect_ratio=body.get("aspect_ratio"),
            resolution=body.get("resolution"),
            quality=body.get("quality"),
            negative_prompt=body.get("negative_prompt"),
            extra=body.get("extra"),
            kinds=kinds,
            ref_count=len(refs),
        )
        default_timeout = engine_config().image_timeout

    cid = "chatcmpl-" + uuid.uuid4().hex[:12]

    def _finalize_media_url(res: dict[str, Any]) -> str:
        if expect == "video" and do_concat:
            merged = _apply_video_concat_result(
                res,
                source_video_path=source_video_path,
                reference_images=refs,
                base_url=base_url,
                previous_video_id=prev_vid or None,
                source_url=source_video_url,
            )
            return str(merged["url"])
        return media_url(res["filename"], base_url=base_url)

    if not stream:
        res, _acc = await asyncio.to_thread(
            run_generation,
            api_prompt,
            expect,
            timeout or default_timeout,
            reference_images=refs,
        )
        m_url = await asyncio.to_thread(_finalize_media_url, res)
        reply = f"![video]({m_url})" if expect == "video" else f"![image]({m_url})"
        return {
            "id": cid,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": response_model,
            "resolved_model": resolved_model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": reply},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }

    async def sse_gen() -> AsyncIterator[bytes]:
        try:
            res, _acc = await asyncio.to_thread(
                run_generation,
                api_prompt,
                expect,
                timeout or default_timeout,
                reference_images=refs,
            )
            m_url = await asyncio.to_thread(_finalize_media_url, res)
            reply = f"![video]({m_url})" if expect == "video" else f"![image]({m_url})"
            delta_payload = {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": response_model,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": reply}, "finish_reason": None}],
            }
            done_payload = {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": response_model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
            yield f"data: {json.dumps(delta_payload, ensure_ascii=False)}\n\n".encode()
            yield f"data: {json.dumps(done_payload, ensure_ascii=False)}\n\n".encode()
            yield b"data: [DONE]\n\n"
        except Exception as exc:  # noqa: BLE001
            err = {"error": {"message": str(exc), "type": "server_error", "code": "muse_engine_error"}}
            yield f"data: {json.dumps(err, ensure_ascii=False)}\n\n".encode()
            yield b"data: [DONE]\n\n"

    return StreamingResponse(
        sse_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class SpeechValidationError(ValueError):
    """Raised on invalid TTS parameters (voice, input text, response_format)."""


def _extract_last_user_text(body: dict[str, Any]) -> str:
    prompt_text, _refs = _extract_chat_media_inputs(body)
    if prompt_text.strip():
        return prompt_text.strip()
    msgs = body.get("messages") or []
    for msg in reversed(msgs):
        if isinstance(msg, dict):
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                return content.strip()
    return ""


async def synthesize_speech(
    *,
    text: str,
    voice: str | None = None,
    language: str | None = None,
    instructions: str | None = None,
    speed: float | None = None,
    response_format: str = "mp3",
    timeout: int | None = None,
    normalize: bool = True,
    allowed_languages: list[str] | None = None,
) -> dict[str, Any]:
    """Validate TTS inputs, synthesize via Muse audio generator, and convert/normalize output."""
    from app.muse_engine.audio_format import (
        BINARY_SPEECH_FORMATS,
        SUPPORTED_SPEECH_FORMATS,
        process_speech_audio,
    )
    from app.muse_engine.voice_speech import build_speech_prompt, preprocess_speech_text
    from app.muse_engine.voices import (
        get_voice_language_code,
        is_voice_allowed,
        resolve_voice,
    )

    clean_text = str(text or "").strip()
    if not clean_text or len(clean_text) > 4096:
        raise SpeechValidationError("input must be non-empty and up to 4096 characters")

    fmt = (response_format or "mp3").strip().lower()
    if fmt not in SUPPORTED_SPEECH_FORMATS:
        raise SpeechValidationError(
            f"Unsupported response_format '{response_format}'. Supported: {', '.join(sorted(SUPPORTED_SPEECH_FORMATS))}."
        )

    voice_info = resolve_voice(
        voice,
        language=language,
        allowed_languages=allowed_languages,
    )
    if not voice_info:
        raise SpeechValidationError(
            f"Voice '{voice or ''}' not found. See GET /v1/audio/voices for available voices."
        )
    if allowed_languages and not is_voice_allowed(voice_info, allowed_languages):
        raise SpeechValidationError(
            f"Voice '{voice_info['name']}' ({voice_info['id']}) language is not enabled."
        )

    lang_code = get_voice_language_code(voice_info)
    processed_text = preprocess_speech_text(clean_text, lang_code)
    if not processed_text:
        raise SpeechValidationError(
            "input has no speakable text left after removing unsupported bracket tags"
        )

    target_bin_fmt = fmt if fmt in BINARY_SPEECH_FORMATS else "mp3"
    upstream_fmt = "wav" if target_bin_fmt in ("wav", "flac", "pcm") else "mp3"
    output_filename = f"tts-{uuid.uuid4().hex[:10]}.{upstream_fmt}"
    prompt = build_speech_prompt(
        text=processed_text,
        voice_id=voice_info["id"],
        voice_name=voice_info["name"],
        instructions=instructions,
        speed=speed,
        language=lang_code,
        output_format=upstream_fmt,
        output_filename=output_filename,
        already_preprocessed=True,
    )

    res, acc_id = await asyncio.to_thread(
        run_generation,
        prompt,
        "audio",
        int(timeout or 180),
        expected_filename=output_filename,
    )
    src_path = str(res["path"])
    final_path, converted, normalized = await asyncio.to_thread(
        process_speech_audio,
        src_path,
        target_bin_fmt,
        normalize=normalize,
    )
    final_filename = final_path.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    import os

    final_size = os.path.getsize(final_path) if os.path.isfile(final_path) else int(res.get("size") or 0)
    return {
        "file_path": final_path,
        "filename": final_filename,
        "bytes": final_size,
        "format": fmt,
        "binary_format": target_bin_fmt,
        "voice_id": voice_info["id"],
        "voice_name": voice_info["name"],
        "language_code": lang_code,
        "converted": converted,
        "normalized": normalized,
        "account_id": acc_id,
        "log": res.get("_engine_log"),
        "attempts": res.get("_engine_attempts"),
    }


async def _chat_speech_completion(
    body: dict[str, Any],
    *,
    resolved_model: str,
    response_model: str,
    timeout: int | None,
    stream: bool,
) -> Any:
    from fastapi.responses import StreamingResponse

    text = _extract_last_user_text(body)
    audio_opts = body.get("audio") if isinstance(body.get("audio"), dict) else {}
    voice = body.get("voice") or audio_opts.get("voice")
    req_fmt = str(audio_opts.get("format") or body.get("response_format") or "mp3").strip().lower()
    if req_fmt in ("url", "json"):
        req_fmt = "mp3"
    speed = body.get("speed")
    language = body.get("language")
    instructions = body.get("instructions")
    base_url = body.get("_base_url")
    cid = "chatcmpl-" + uuid.uuid4().hex[:12]

    if not stream:
        res = await synthesize_speech(
            text=text,
            voice=voice,
            language=language,
            instructions=instructions,
            speed=speed,
            response_format=req_fmt,
            timeout=timeout,
        )
        m_url = media_url(res["filename"], base_url=base_url)
        reply = f"[audio]({m_url})"
        return {
            "id": cid,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": response_model,
            "resolved_model": resolved_model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": reply},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }

    async def sse_gen() -> AsyncIterator[bytes]:
        try:
            res = await synthesize_speech(
                text=text,
                voice=voice,
                language=language,
                instructions=instructions,
                speed=speed,
                response_format=req_fmt,
                timeout=timeout,
            )
            m_url = media_url(res["filename"], base_url=base_url)
            reply = f"[audio]({m_url})"
            delta_payload = {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": response_model,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": reply}, "finish_reason": None}],
            }
            done_payload = {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": response_model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
            yield f"data: {json.dumps(delta_payload, ensure_ascii=False)}\n\n".encode()
            yield f"data: {json.dumps(done_payload, ensure_ascii=False)}\n\n".encode()
            yield b"data: [DONE]\n\n"
        except Exception as exc:  # noqa: BLE001
            err = {"error": {"message": str(exc), "type": "server_error", "code": "muse_engine_error"}}
            yield f"data: {json.dumps(err, ensure_ascii=False)}\n\n".encode()
            yield b"data: [DONE]\n\n"

    return StreamingResponse(
        sse_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def chat_completions(body: dict[str, Any]) -> Any:
    """Return StreamingResponse-compatible SSE OR dict for OpenAI /v1/chat/completions."""
    from app.muse_engine.model_aliases import resolve_model

    raw_model = str(body.get("model") or "").strip()
    resolved_model = resolve_model(raw_model, default="muse-spark")
    model = raw_model or resolved_model
    stream = bool(body.get("stream"))
    timeout_i = _parse_timeout(body.get("timeout"))
    if resolved_model in ("muse-image", "muse-video"):
        return await _chat_media_completion(
            body,
            resolved_model=resolved_model,
            response_model=model,
            timeout=timeout_i,
            stream=stream,
        )
    if resolved_model == "muse-tts":
        return await _chat_speech_completion(
            body,
            resolved_model=resolved_model,
            response_model=model,
            timeout=timeout_i,
            stream=stream,
        )
    prompt = _messages_to_prompt(body)
    timing = _new_request_timing()

    if not stream:
        text, timing = await run_text_completion(prompt, timeout=timeout_i, timing=timing)
        return {
            "id": "chatcmpl-" + uuid.uuid4().hex[:12],
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
            },
            "muse_timing": timing,
        }

    cid = "chatcmpl-" + uuid.uuid4().hex[:12]

    def _on_start() -> list[bytes]:
        payload = {
            "id": cid,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}],
        }
        return [f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()]

    def _on_delta(d: str) -> list[bytes]:
        payload = {
            "id": cid,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "delta": {"content": d}, "finish_reason": None}],
        }
        return [f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()]

    def _on_done(_full: str, t: dict[str, Any]) -> list[bytes]:
        payload = {
            "id": cid,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "muse_timing": t,
        }
        return [
            f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode(),
            b"data: [DONE]\n\n",
        ]

    def _on_error(msg: str) -> list[bytes]:
        err = {
            "error": {
                "message": msg,
                "type": "server_error",
                "code": "muse_engine_error",
            }
        }
        return [
            f"data: {json.dumps(err, ensure_ascii=False)}\n\n".encode(),
            b"data: [DONE]\n\n",
        ]

    return await stream_text_sse(
        prompt=prompt,
        timeout=timeout_i,
        timing=timing,
        on_start=_on_start,
        on_delta=_on_delta,
        on_done=_on_done,
        on_error=_on_error,
    )


async def responses_completions(body: dict[str, Any]) -> Any:
    """Serve OpenAI /v1/responses and /responses (non-stream JSON or Responses SSE)."""
    from app.compat_api import (
        ResponsesStreamSerializer,
        estimate_tokens,
        responses_non_stream_payload,
        responses_to_chat,
    )
    from app.muse_engine.model_aliases import resolve_model

    chat_body = responses_to_chat(body)
    raw_model = str(chat_body.get("model") or "").strip()
    resolved_model = resolve_model(raw_model, default="muse-spark")
    model = raw_model or resolved_model
    prompt = _messages_to_prompt(chat_body)
    stream = bool(chat_body.get("stream"))
    timeout_i = _parse_timeout(chat_body.get("timeout"))
    timing = _new_request_timing()
    in_tokens = estimate_tokens(body.get("instructions"), body.get("input"), body.get("tools"))

    if not stream:
        text, timing = await run_text_completion(prompt, timeout=timeout_i, timing=timing)
        return responses_non_stream_payload(
            model=model,
            text=text,
            input_tokens=in_tokens,
            timing=timing,
        )

    ser = ResponsesStreamSerializer(model=model, input_tokens=in_tokens)
    return await stream_text_sse(
        prompt=prompt,
        timeout=timeout_i,
        timing=timing,
        on_start=ser.on_start,
        on_delta=ser.on_delta,
        on_done=ser.on_done,
        on_error=ser.on_error,
    )


async def anthropic_messages(body: dict[str, Any]) -> Any:
    """Serve Anthropic /v1/messages (non-stream JSON or Anthropic SSE)."""
    from app.compat_api import (
        AnthropicStreamSerializer,
        anthropic_messages_to_chat,
        anthropic_non_stream_payload,
        estimate_tokens,
    )
    from app.muse_engine.model_aliases import resolve_model

    chat_body = anthropic_messages_to_chat(body)
    raw_model = str(chat_body.get("model") or "").strip()
    resolved_model = resolve_model(raw_model, default="muse-spark")
    model = raw_model or resolved_model
    prompt = _messages_to_prompt(chat_body)
    stream = bool(chat_body.get("stream"))
    timeout_i = _parse_timeout(chat_body.get("timeout"))
    timing = _new_request_timing()
    in_tokens = estimate_tokens(body.get("system"), body.get("messages"), body.get("tools"))

    if not stream:
        text, timing = await run_text_completion(prompt, timeout=timeout_i, timing=timing)
        return anthropic_non_stream_payload(
            model=model,
            text=text,
            input_tokens=in_tokens,
            timing=timing,
        )

    ser = AnthropicStreamSerializer(model=model, input_tokens=in_tokens)
    return await stream_text_sse(
        prompt=prompt,
        timeout=timeout_i,
        timing=timing,
        on_start=ser.on_start,
        on_delta=ser.on_delta,
        on_done=ser.on_done,
        on_error=ser.on_error,
    )


def local_models(*, include_aliases: bool = False) -> dict[str, Any]:
    from app.muse_engine.model_aliases import model_catalog

    return model_catalog(include_aliases=include_aliases)


def _proxy_server_for(aid: str) -> str:
    """每次检测/分配都换一条新 SID。账号上存的旧出口经常已经失效。"""
    from app.config import get_settings
    from app.signup.protocol import fresh_sticky_proxy, pick_proxy

    fresh = fresh_sticky_proxy()
    if fresh:
        return fresh
    proxy = pool_store.get_proxy(aid) or {}
    server = str(proxy.get("server") or "").strip()
    if server:
        return server
    return pick_proxy(getattr(get_settings(), "proxies", "") or "") or ""


def _lease_workspace(aid: str, server: str) -> dict[str, Any]:
    """用浏览器 TLS 指纹协议租 standard 工作区（兼容旧调用）。"""
    return provision_vm(aid, vm_type="standard", proxy_override={"server": server} if server else None)


def _mark_checkpoint_invalid(
    aid: str,
    *,
    checkpoint_url: str = "",
    message: str = "",
    cookies: dict[str, str] | None = None,
    cookies_exp: dict | None = None,
) -> str:
    msg = (message or "").strip() or (
        "账号触发 Meta 安全检查点 (checkpointRequired)，需在浏览器完成人机/身份验证"
        + (f": {checkpoint_url}" if checkpoint_url else "")
    )
    kw: dict[str, Any] = {
        "ok": False,
        "assigned": False,
        "checked": True,
        "last_error": msg[:300],
    }
    if cookies and cookies.get("hatch_sess"):
        kw["cookies"] = cookies
        if cookies_exp is not None:
            kw["cookies_exp"] = cookies_exp
        kw["touch_keepalive"] = True
    try:
        pool_store.update(aid, **kw)
    except Exception:
        pass
    _drop_protocol_worker_safe(aid)
    return msg


def _reconcile_session_result(
    aid: str,
    result: dict[str, Any],
    cookies: dict[str, str],
    expires: dict,
    *,
    proxy: dict | None = None,
    relogged: bool = False,
    method: str = "",
) -> dict[str, Any]:
    cur_cookies = dict(result.get("cookies") or cookies or {})
    cur_exp = dict(result.get("cookies_exp") or result.get("expires") or expires or {})
    assigned = bool(result.get("assigned"))
    status = str(result.get("status") or ("assigned" if assigned else "none"))
    vm_state = result.get("vm_state")
    refreshed = bool(result.get("refreshed"))

    if result.get("checkpoint_required"):
        cp_url = str(result.get("checkpoint_url") or "")
        cp_msg = _mark_checkpoint_invalid(
            aid,
            checkpoint_url=cp_url,
            message=str(result.get("error") or result.get("message") or ""),
            cookies=cur_cookies,
            cookies_exp=cur_exp,
        )
        return {
            "ok": False,
            "relogged": relogged,
            "method": method,
            "assigned": False,
            "checkpoint_required": True,
            "checkpoint_url": cp_url,
            "status": "unavailable",
            "vm_state": None,
            "refreshed": refreshed,
            "error": cp_msg,
            "message": cp_msg,
            "note": cp_msg,
            "cookies": cur_cookies,
            "cookies_exp": cur_exp,
            "session": result.get("session"),
        }

    provision_error = ""
    if not assigned and status != "unavailable":
        try:
            provision_vm(aid, proxy_override=proxy)
            result, proxy = _renew_session_with_proxy_fallback(
                aid,
                *pool_store.get_cookies(aid),
                proxy=proxy,
                wake_vm=True,
                require_assigned=False,
            )
            if result.get("checkpoint_required"):
                return _reconcile_session_result(
                    aid, result, cur_cookies, cur_exp, proxy=proxy, relogged=relogged, method=method
                )
            cur_cookies = dict(result.get("cookies") or cur_cookies)
            cur_exp = dict(result.get("cookies_exp") or result.get("expires") or cur_exp)
            assigned = bool(result.get("assigned"))
            status = str(result.get("status") or status)
            vm_state = result.get("vm_state")
            refreshed = refreshed or bool(result.get("refreshed"))
        except MuseCheckpointError as cp_exc:
            cp_msg = _mark_checkpoint_invalid(
                aid,
                checkpoint_url=cp_exc.checkpoint_url,
                message=str(cp_exc),
                cookies=cur_cookies,
                cookies_exp=cur_exp,
            )
            return {
                "ok": False,
                "relogged": relogged,
                "method": method,
                "assigned": False,
                "checkpoint_required": True,
                "checkpoint_url": cp_exc.checkpoint_url,
                "status": "unavailable",
                "vm_state": None,
                "refreshed": refreshed,
                "error": cp_msg,
                "message": cp_msg,
                "note": cp_msg,
                "cookies": cur_cookies,
                "cookies_exp": cur_exp,
                "session": result.get("session"),
            }
        except MuseAuthError:
            raise
        except Exception as _prov_err:  # noqa: BLE001
            provision_error = str(_prov_err)[:160]

    if proxy and not (pool_store.get_proxy(aid) or {}).get("server"):
        try:
            pool_store.update(aid, proxy=proxy)
        except Exception:
            pass
    pool_store.apply_session_renewal(
        aid,
        cur_cookies,
        cur_exp,
        ok=True,
        assigned=assigned,
    )
    note = ""
    if not assigned:
        if status == "unavailable":
            note = "登录态有效，但工作区暂不可用 (status=unavailable)"
        elif provision_error:
            if "403" in provision_error:
                note = "账号未完成激活（需先 $1 验卡 + accept-tos），暂时无法租用工作区"
            else:
                note = f"工作区租用失败：{provision_error}"
        else:
            note = str(result.get("message") or "") or "工作区尚未分配（等 VM 供货）"
    return {
        "ok": True,
        "relogged": relogged,
        "method": method,
        "assigned": assigned,
        "checkpoint_required": False,
        "checkpoint_url": "",
        "status": status,
        "vm_state": vm_state,
        "refreshed": refreshed,
        "message": ("" if assigned else (result.get("message") or note)),
        "note": note,
        "cookies": cur_cookies,
        "cookies_exp": cur_exp,
        "session": result.get("session"),
    }


def _public_session_result(res: dict[str, Any]) -> dict[str, Any]:
    return {
        k: v
        for k, v in res.items()
        if k not in ("cookies", "cookies_exp", "session")
    }


_PREWARM_LOCK = threading.Lock()


def prewarm_protocol_pool(*, max_accounts: int = 4) -> dict[str, Any]:
    """Establish & maintain warm Noise WebSocket workers for healthy assigned accounts."""
    if engine_backend() != "protocol":
        return {"ok": True, "skipped": True, "reason": "not_protocol", "warmed": 0}
    if not _PREWARM_LOCK.acquire(blocking=False):
        return {"ok": True, "skipped": True, "reason": "busy", "warmed": 0}
    try:
        from app.muse_engine.protocol_pool import get_worker, has_warm_worker

        now = int(time.time())
        warmed = 0
        failed = 0
        candidates = []
        for row in pool_store.list_raw():
            if not row.get("enabled", 1) or row.get("ok") not in (1, True) or row.get("assigned") == 0:
                continue
            if pool_store.is_quota_exhausted(row.get("quota_cache")):
                continue
            cd = row.get("cooldown_until")
            if cd and int(cd) > now:
                continue
            candidates.append(row)

        for row in candidates[:max_accounts]:
            aid = str(row["id"])
            if has_warm_worker(aid):
                continue
            try:
                acc = pool_store.get_public(aid, include_secrets=True) or row
                cookies, _exp = _renew_if_needed(acc, skip_http_if_warm=False, allow_relogin=False)
                proxy = _account_proxy(acc)
                worker = get_worker(aid)

                async def _warm_conn(w=worker, ck=cookies, px=proxy):
                    await w.acquire(ck, px)
                    await w.release()

                worker.call(_warm_conn(), timeout=45)
                warmed += 1
            except Exception as exc:  # noqa: BLE001
                failed += 1
                logger.debug("protocol prewarm skipped for %s: %s", aid, exc)
        return {"ok": True, "warmed": warmed, "failed": failed}
    finally:
        _PREWARM_LOCK.release()


def test_account_session(aid: str, *, auto_relogin: bool = True) -> dict[str, Any]:
    cookies, expires = pool_store.get_cookies(aid)
    acc = pool_store.get(aid) or {"id": aid}
    proxy = _account_proxy(acc)
    if not proxy:
        server = _proxy_server_for(aid)
        proxy = {"server": server} if server else None
    try:
        if not cookies.get("hatch_sess"):
            raise MuseAuthError("missing_hatch_sess")
        try:
            result, used_proxy = _renew_session_with_proxy_fallback(
                aid,
                cookies,
                expires,
                proxy=proxy,
                wake_vm=True,
                require_assigned=False,
            )
            reconciled = _reconcile_session_result(
                aid, result, cookies, expires, proxy=used_proxy, relogged=False
            )
            return _public_session_result(reconciled)
        except MuseAuthError:
            if not auto_relogin or not pool_store.get_login_material(aid).get("can_relogin"):
                raise
            relog_res = relogin_account(aid, force=True, verify_session=True)
            return _public_session_result(relog_res)
    except MuseProxyError as exc:
        msg = str(exc)
        pool_store.update(aid, checked=True, last_error=msg[:300])
        return {"ok": False, "proxy_error": True, "error": msg}
    except MuseAuthError as exc:
        msg = str(exc)
        pool_store.update(aid, ok=False, checked=True, last_error=msg[:300])
        return {"ok": False, "error": msg}
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        geo_blocked = ("403" in msg) or ("地区" in msg) or ("access" in msg.lower())
        if geo_blocked:
            # 403 只说明出口/地区被拦，不能据此判定 Cookie 失效
            pool_store.update(aid, checked=True, last_error=msg[:300])
            return {"ok": False, "geo_blocked": True, "error": msg}
        pool_store.update(aid, checked=True, last_error=msg[:300])
        return {"ok": False, "error": msg}


# --- P3: image / video generation -------------------------------------------

def provision_vm(
    aid: str,
    vm_type: str = "standard",
    *,
    proxy_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """用浏览器 TLS 指纹（HttpMuseClient / curl_cffi）租用工作区 VM。"""
    from app.signup.protocol import HttpMuseClient, MuseProtocolError, MuseSession

    cookies, expires = pool_store.get_cookies(aid)
    if not cookies.get("hatch_sess"):
        raise MuseAuthError("缺少 hatch_sess，无法租用工作区")
    row = pool_store.get(aid) or {"id": aid}
    proxy_dict = proxy_override if proxy_override is not None else _account_proxy(row)
    if not proxy_dict:
        server = _proxy_server_for(aid)
        proxy_dict = {"server": server} if server else None
    proxy_url = _proxy_dict_to_url(proxy_dict)

    fp: dict[str, Any] = {}
    raw_fp = row.get("fingerprint_json")
    if raw_fp:
        try:
            parsed = json.loads(raw_fp)
            if isinstance(parsed, dict):
                fp = parsed
        except json.JSONDecodeError:
            fp = {}

    async def _do_lease() -> tuple[dict[str, Any], MuseSession]:
        sess = MuseSession(
            cookies=dict(cookies),
            cookies_exp=dict(expires or {}),
            fingerprint=fp,
            proxy_url=proxy_url,
            email=str(row.get("email") or ""),
        )
        sess.hatch_sess = cookies.get("hatch_sess") or ""
        client = HttpMuseClient("https://muse.ai", proxy=proxy_url or None)
        try:
            data = await client.lease_vm(sess, vm_type)
            return data, sess
        except MuseProtocolError as exc:
            if exc.status_code == 401:
                raise MuseAuthError("会话认证失败 (/api/hatch/lease-vm HTTP 401)") from None
            if exc.status_code == 403:
                cp = MuseEngine.probe_unavailable_reason(dict(sess.cookies), proxy=proxy_dict)
                if cp.get("checkpoint_required"):
                    cp_url = str(cp.get("checkpoint_url") or "")
                    raise MuseCheckpointError(
                        "账号触发 Meta 安全检查点 (checkpointRequired)，需在浏览器完成人机/身份验证"
                        + (f": {cp_url}" if cp_url else ""),
                        checkpoint_url=cp_url,
                    ) from None
                # 某些已验卡账号尚未 accept-tos；补一次后再试 lease-vm。
                try:
                    await client.accept_tos(sess)
                    data = await client.lease_vm(sess, vm_type)
                    return data, sess
                except MuseProtocolError as exc2:
                    if exc2.status_code == 401:
                        raise MuseAuthError("会话认证失败 (/api/hatch/lease-vm HTTP 401)") from None
                    raise MuseGenerationError(
                        f"lease-vm HTTP {exc2.status_code}: {exc2.message[:160]}"
                    ) from None
            raise MuseGenerationError(
                f"lease-vm HTTP {exc.status_code}: {exc.message[:160]}"
            ) from None

    data, sess = _run_coro_sync(_do_lease)
    new_cookies = dict(sess.cookies or cookies)
    new_exp = {k: int(v) for k, v in (sess.cookies_exp or expires or {}).items() if v}
    if new_cookies.get("hatch_sess"):
        pool_store.update(aid, cookies=new_cookies, cookies_exp=new_exp or None, checked=True)
    if data.get("status") != "assigned" or not data.get("gatewayUrl"):
        raise MuseGenerationError(f"lease-vm 未返回 assigned: {str(data)[:160]}")
    pool_store.update(aid, assigned=True, ok=True, checked=True)
    return {
        "ok": True,
        "vm_name": data.get("vmName"),
        "vm_id": data.get("vmId"),
        "gateway": data.get("gatewayUrl"),
    }


def relogin_account(
    aid: str, *, force: bool = False, verify_session: bool = True
) -> dict[str, Any]:
    """纯协议自动重登（密码优先，不可用或未设密时自动走邮箱 OTP + Meta bootstrap）。"""
    from app.config import get_settings
    from app.signup import store as signup_store
    from app.signup.protocol import (
        MuseProtocolError,
        MuseSession,
        fresh_sticky_proxy,
        get_muse_client,
        pick_proxy,
    )

    lock = _get_relogin_lock(aid)
    with lock:
        if not force and (time.monotonic() - _LAST_RELOGIN_OK.get(aid, 0.0) < 30.0):
            cur_cookies, cur_exp = pool_store.get_cookies(aid)
            if cur_cookies.get("hatch_sess"):
                proxy = pool_store.get_proxy(aid)
                try:
                    res, _ = _renew_session_with_proxy_fallback(
                        aid,
                        cur_cookies,
                        cur_exp,
                        proxy=proxy,
                        wake_vm=True,
                        require_assigned=False,
                    )
                    pool_store.apply_session_renewal(
                        aid,
                        res.get("cookies") or cur_cookies,
                        res.get("cookies_exp") or cur_exp,
                        ok=True,
                        assigned=bool(res.get("assigned")),
                    )
                    return {
                        "ok": True,
                        "cookies": res.get("cookies") or cur_cookies,
                        "relogged": False,
                        "reused_recent": True,
                        "assigned": bool(res.get("assigned")),
                        "status": res.get("status"),
                        "vm_state": res.get("vm_state"),
                        "message": res.get("message") or "",
                        "session": res.get("session"),
                    }
                except Exception:
                    pass

        mat = pool_store.get_login_material(aid)
        email = mat["email"]
        pwd = mat["password"]
        mail_secret = dict(mat["mail_secret"] or {})
        mail_ready = bool(mat["mail_ready"])
        signup_item_id = mat["signup_item_id"]
        if not email or (not pwd and not mail_ready):
            raise MuseAuthError("账号缺少密码与可用邮箱物料，无法自动重登；请补充密码或重新导入 Cookie")

        settings = get_settings()
        proxies_raw = getattr(settings, "proxies", "") or ""
        saved_proxy = mat["proxy"]
        saved_url = _proxy_dict_to_url(saved_proxy)
        if "{sid}" in proxies_raw:
            init_proxy = fresh_sticky_proxy() or saved_url
        else:
            init_proxy = pick_proxy(proxies_raw) or saved_url

        sess = MuseSession(
            email=email,
            fingerprint=dict(mat["fingerprint"] or {}),
            proxy_url=init_proxy or "",
        )
        region = mat["region"] or "US"
        tried_proxies: set[str] = ({init_proxy} if init_proxy else set())
        login_method = ""

        async def _run() -> None:
            nonlocal login_method
            client = get_muse_client(proxy=sess.proxy_url or None)

            def _save_rotated_token() -> None:
                rot = getattr(client, "rotated_refresh_token", "")
                if rot and signup_item_id:
                    try:
                        signup_store.merge_secret(signup_item_id, {"refresh_token": rot})
                    except Exception:
                        pass
                    mail_secret["refresh_token"] = rot
                    try:
                        client.rotated_refresh_token = ""
                    except Exception:
                        pass

            otp_resp: dict[str, Any] | None = None
            otp_sent_at = time.time() - 15
            for pre_round in range(6):
                client = get_muse_client(proxy=sess.proxy_url or None)
                try:
                    await client.restart(sess, resume=False)
                    otp_sent_at = time.time() - 15
                    otp_resp = await client.send_otp(sess, email, region)
                    break
                except MuseProtocolError as exc:
                    if exc.status_code == 403 and pre_round < 5:
                        nxt = fresh_sticky_proxy(exclude=tried_proxies)
                        if nxt and nxt not in tried_proxies:
                            tried_proxies.add(nxt)
                            sess.proxy_url = nxt
                            continue
                    raise
            assert otp_resp is not None

            flow = str(otp_resp.get("flow") or "").lower()
            has_acct = bool(otp_resp.get("has_muse_account"))
            pla = bool(otp_resp.get("password_login_available"))
            if flow == "register" and not has_acct:
                raise MuseAuthError("Muse 返回 flow=register（账号未注册或已不存在），无法重登")

            logged_in = False
            if pwd and pla:
                try:
                    await client.confirm_password(sess, pwd, remember_device=True)
                    logged_in = True
                    login_method = "password"
                except MuseProtocolError as exc:
                    if not mail_ready or exc.status_code >= 500 or exc.status_code == 403:
                        raise
                    logger.warning(
                        "relogin %s confirm-password failed (%s), falling back to email OTP",
                        aid,
                        exc.message,
                    )

            if not logged_in:
                if not mail_ready:
                    raise MuseAuthError(
                        "该账号未开放密码登录或缺少密码，且无可用邮箱物料，无法自动重登"
                    )
                try:
                    code = await client.fetch_otp_from_mail(
                        email, mail_secret, lengths=(6, 8), since_ts=otp_sent_at
                    )
                finally:
                    _save_rotated_token()
                if not code:
                    raise MuseAuthError("邮箱未收到登录验证码，自动重登失败")
                otp_data = await client.confirm_otp(sess, code, remember_device=True)
                if (
                    isinstance(otp_data, dict)
                    and otp_data.get("registration_state") == "completion_required"
                ):
                    raise MuseAuthError(
                        "Muse 要求注册补全资料（completion_required），账号可能已被重置"
                    )
                login_method = "otp"

            if sess.frl_access_token:
                for b_round in range(3):
                    client = get_muse_client(proxy=sess.proxy_url or None)
                    try:
                        await client.bootstrap(sess)
                        break
                    except MuseProtocolError as exc:
                        if exc.status_code == 403 and b_round < 2:
                            nxt = fresh_sticky_proxy(exclude=tried_proxies)
                            if nxt and nxt not in tried_proxies:
                                tried_proxies.add(nxt)
                                sess.proxy_url = nxt
                                continue
                        raise

        try:
            _run_coro_sync(_run)
        except MuseProtocolError as exc:
            msg = f"自动重登协议错误 ({exc.status_code} {exc.message})"
            pool_store.update(aid, ok=False, checked=True, last_error=msg[:300])
            raise MuseAuthError(msg) from exc
        except MuseAuthError as exc:
            pool_store.update(aid, ok=False, checked=True, last_error=str(exc)[:300])
            raise
        except Exception as exc:  # noqa: BLE001
            msg = f"自动重登异常: {exc}"[:300]
            pool_store.update(aid, ok=False, checked=True, last_error=msg)
            raise MuseAuthError(msg) from exc

        cookies = dict(sess.cookies or {})
        cookies_exp = dict(getattr(sess, "cookies_exp", None) or {})
        if not cookies.get("hatch_sess"):
            pool_store.update(aid, ok=False, checked=True, last_error="重登成功但未拿到 hatch_sess")
            raise MuseAuthError("重登成功但未拿到 hatch_sess")

        working_proxy = {"server": sess.proxy_url} if sess.proxy_url else saved_proxy
        _drop_protocol_worker_safe(aid)
        if working_proxy and not (saved_proxy and (saved_proxy.get("username") or saved_proxy.get("password"))):
            pool_store.update(aid, proxy={"server": sess.proxy_url} if sess.proxy_url else None)

        if verify_session and getattr(settings, "signup_client", "http").strip().lower() not in ("mock", "fake"):
            result, working_proxy = _renew_session_with_proxy_fallback(
                aid,
                cookies,
                cookies_exp,
                proxy=working_proxy,
                wake_vm=True,
                require_assigned=False,
            )
            reconciled = _reconcile_session_result(
                aid,
                result,
                cookies,
                cookies_exp,
                proxy=working_proxy,
                relogged=True,
                method=login_method,
            )
            _LAST_RELOGIN_OK[aid] = time.monotonic()
            return reconciled

        pool_store.apply_session_renewal(
            aid,
            cookies,
            cookies_exp,
            ok=True,
            assigned=True if getattr(settings, "signup_client", "http").strip().lower() in ("mock", "fake") else None,
        )
        _LAST_RELOGIN_OK[aid] = time.monotonic()
        return {
            "ok": True,
            "cookies": cookies,
            "cookies_exp": cookies_exp,
            "relogged": True,
            "method": login_method,
            "assigned": True,
            "checkpoint_required": False,
            "status": "assigned",
            "message": "",
        }


def relogin_password(aid: str) -> dict[str, Any]:
    """Backward-compatible wrapper for relogin_account."""
    return relogin_account(aid, force=True, verify_session=True)


def keepalive_account(aid: str) -> dict[str, Any]:
    """保活：/api/session?vm_state=live 续签；401 或缺 hatch_sess 时自动重登再续签。"""
    cookies, expires = pool_store.get_cookies(aid)
    acc = pool_store.get(aid) or {"id": aid}
    proxy = _account_proxy(acc)
    try:
        if not cookies.get("hatch_sess"):
            raise MuseAuthError("missing hatch_sess")
        result, used_proxy = _renew_session_with_proxy_fallback(
            aid,
            cookies,
            expires,
            proxy=proxy,
            wake_vm=True,
            require_assigned=False,
        )
        reconciled = _reconcile_session_result(
            aid, result, cookies, expires, proxy=used_proxy, relogged=False
        )
        return _public_session_result(reconciled)
    except MuseAuthError as auth_exc:
        if not pool_store.get_login_material(aid).get("can_relogin"):
            pool_store.update(aid, ok=False, checked=True, last_error=str(auth_exc)[:300])
            raise
        relog = relogin_account(aid, force=True, verify_session=True)
        return _public_session_result(relog)


def quota(aid: str, *, auto_relogin: bool = True) -> dict[str, Any]:
    """Fetch real weekly/topup quota via HTTP Next-Action; falls back to CDP if needed."""
    from app.muse_engine.quota_http import fetch_quota_with_cookies

    cookies, expires = pool_store.get_cookies(aid)
    acc = pool_store.get(aid) or {"id": aid}
    proxy = _account_proxy(acc)

    def _fetch_once(cur_cookies: dict[str, str], cur_exp: dict[str, Any], cur_proxy: dict | None):
        try:
            return fetch_quota_with_cookies(cur_cookies, cur_exp, proxy=cur_proxy), cur_proxy
        except MuseProxyError as first_exc:
            if "407" in str(first_exc) or (cur_proxy and (cur_proxy.get("username") or cur_proxy.get("password"))):
                raise
            fresh_server = _proxy_server_for(aid)
            cur_server = (cur_proxy or {}).get("server") or ""
            if not fresh_server or fresh_server == cur_server:
                raise
            alt_proxy = {"server": fresh_server}
            return fetch_quota_with_cookies(cur_cookies, cur_exp, proxy=alt_proxy), alt_proxy

    try:
        if not cookies.get("hatch_sess"):
            raise MuseAuthError("missing_hatch_sess")
        try:
            (q, merged_cookies, merged_exp, changed), used_proxy = _fetch_once(cookies, expires, proxy)
        except MuseAuthError:
            if not auto_relogin or not pool_store.get_login_material(aid).get("can_relogin"):
                raise
            relog = relogin_account(aid, force=True, verify_session=True)
            if relog.get("checkpoint_required"):
                raise MuseCheckpointError(
                    str(relog.get("error") or relog.get("message") or "账号触发 Meta 安全检查点"),
                    checkpoint_url=str(relog.get("checkpoint_url") or ""),
                )
            if not relog.get("ok"):
                raise MuseAuthError(str(relog.get("error") or relog.get("message") or "relogin_failed"))
            cookies = relog.get("cookies") or pool_store.get_cookies(aid)[0]
            expires = relog.get("cookies_exp") or pool_store.get_cookies(aid)[1]
            proxy = _account_proxy(pool_store.get(aid) or acc)
            (q, merged_cookies, merged_exp, changed), used_proxy = _fetch_once(cookies, expires, proxy)

        if used_proxy and not (pool_store.get_proxy(aid) or {}).get("server"):
            try:
                pool_store.update(aid, proxy=used_proxy)
            except Exception:
                pass
        return pool_store.merge_quota_refresh(
            aid,
            q,
            cookies=merged_cookies if changed else None,
            cookies_exp=merged_exp if changed else None,
        )
    except MuseCheckpointError as cp_exc:
        _mark_checkpoint_invalid(
            aid,
            checkpoint_url=cp_exc.checkpoint_url,
            message=str(cp_exc),
            cookies=cookies,
            cookies_exp=expires,
        )
        raise
    except MuseAuthError as exc:
        pool_store.update(aid, ok=False, checked=True, last_error=str(exc)[:300])
        raise
    except MuseProxyError:
        raise
    except Exception as http_exc:  # noqa: BLE001
        if engine_backend() != "protocol":
            eng = get_engine()
            if hasattr(eng, "quota"):
                try:
                    q = eng.quota(cookies, expires, account_id=aid)
                    return pool_store.merge_quota_refresh(aid, q)
                except Exception:
                    pass
        raise MuseGenerationError(str(http_exc)) from http_exc


def reset_account_vm(aid: str) -> dict[str, Any]:
    """Reset an account's Muse Hatch VM (POST /api/hatch/replace-vm) to wipe stale agent memory."""
    from app.muse_engine.quota_http import (
        fetch_live_session_http,
        replace_vm_http,
        sync_vm_selection_best_effort,
    )

    acc = pool_store.get(aid)
    if not acc:
        raise MuseGenerationError("account_not_found")
    cookies, expires = pool_store.get_cookies(aid)
    if not cookies or not cookies.get("hatch_sess"):
        raise MuseAuthError("账号缺少 hatch_sess Cookie")
    proxy = _account_proxy(acc)

    sess = fetch_live_session_http(cookies, proxy=proxy, timeout=20.0)
    old_vm_id = str(sess.get("vm_id") or "").strip()
    if not old_vm_id:
        raise MuseGenerationError("当前账号尚未分配可用工作区 VM")
    vm_sel = sess.get("vm_selection") if isinstance(sess.get("vm_selection"), dict) else {}
    expected_rev = vm_sel.get("revision")

    _drop_protocol_worker_safe(aid)
    rep = replace_vm_http(
        cookies,
        old_vm_id,
        destination_type="standard",
        intent="reset",
        proxy=proxy,
        timeout=60.0,
    )
    new_vm_id = str(rep.get("vmId") or "").strip()
    new_gw = str(rep.get("gatewayUrl") or "").strip()
    synced = False
    if new_vm_id and new_gw:
        synced = sync_vm_selection_best_effort(
            cookies,
            new_vm_id,
            new_gw,
            expected_rev if isinstance(expected_rev, int) else None,
            proxy=proxy,
            timeout=20.0,
        )

    vm_state = str(rep.get("vmState") or "")
    try:
        renewed, _ = _renew_session_with_proxy_fallback(
            aid,
            cookies,
            expires,
            proxy=proxy,
            wake_vm=True,
            require_assigned=False,
        )
        new_cookies = renewed.get("cookies") or cookies
        new_exp = renewed.get("cookies_exp") or expires
        pool_store.apply_session_renewal(aid, new_cookies, new_exp, ok=True, assigned=True)
        vm_state = str((renewed.get("session") or {}).get("vm_state") or vm_state)
    except Exception as wake_exc:  # noqa: BLE001
        logger.warning("post-reset wake/renew warning for %s: %s", aid, wake_exc)
        pool_store.update(aid, ok=True, assigned=True, checked=True, last_error="")

    pool_store.clear_all_cooldowns(aid)
    _drop_protocol_worker_safe(aid)
    return {
        "ok": True,
        "id": aid,
        "old_vm_id": old_vm_id,
        "vm_id": new_vm_id,
        "gateway_url": new_gw,
        "vm_selection_synced": synced,
        "vm_state": vm_state,
        "message": f"工作区 VM 已重置（{old_vm_id[:8]} → {new_vm_id[:8]}）",
    }


def media_url(name: str, *, base_url: str | None = None) -> str:
    from app.config import get_settings

    base = (base_url or getattr(get_settings(), "public_base", None) or "").rstrip("/")
    return f"{base}/v1/media/{name}" if base else f"/v1/media/{name}"


def media_path(name: str) -> str:
    import os

    return os.path.join(engine_config().media_dir, name)


def prepare_reference_images(images: list[str]) -> list[str]:
    """Validate and snapshot refs as data URLs before queuing."""
    import base64
    import binascii

    from app.muse_engine.engine import (
        MAX_REFERENCE_TOTAL_BYTES,
        MuseGenerationError,
        RefImageSafetyError,
    )

    engine = get_engine()
    prepared: list[str] = []
    total_bytes = 0
    for index, image in enumerate(images):
        try:
            b64, mime = engine._normalize_image(image)
            data = base64.b64decode(b64, validate=True)
        except (RefImageSafetyError, MuseGenerationError, binascii.Error, ValueError) as exc:
            raise MuseGenerationError(f"images[{index}]: {exc}") from exc
        total_bytes += len(data)
        if total_bytes > MAX_REFERENCE_TOTAL_BYTES:
            raise MuseGenerationError(
                f"参考素材总大小超过 {MAX_REFERENCE_TOTAL_BYTES // (1024 * 1024)} MiB 限制"
            )
        prepared.append(f"data:{mime};base64,{b64}")
    return prepared


def run_generation(
    prompt: str,
    expect: str,
    timeout: int | None = None,
    *,
    reference_images: list[str] | None = None,
    on_progress=None,
    expected_filename: str | None = None,
) -> tuple[dict[str, Any], str]:
    """Run the selected protocol/CDP backend; returns (result_dict, account_id)."""
    engine = get_engine()
    engine.start()
    cfg = engine_config()
    if timeout is None:
        timeout = cfg.video_timeout if expect == "video" else cfg.image_timeout
    last_err: Exception | None = None
    t0 = time.time()
    log_lines: list[dict[str, Any]] = []
    attempts: list[dict[str, Any]] = []

    def _log(msg: str, level: str = "info") -> None:
        log_lines.append({"t": int(time.time() * 1000), "lv": level, "msg": str(msg)[:300]})

    def _acc_label(acc_row: dict[str, Any]) -> str:
        try:
            from app.pool import store as _ps

            row = _ps.get(str(acc_row.get("id"))) or {}
            return str(row.get("label") or row.get("name") or "")
        except Exception:
            return ""

    _log(f"开始生成 · {expect} · 提示词 {prompt[:60]}")
    cfg2 = engine_config()
    max_attempts = max(1, min(int(getattr(cfg2, "acct_rotate_attempts", 5) or 5), 8))
    tried_ids: set[str] = set()
    relogged_ids: set[str] = set()
    pending_retry_acc: dict[str, Any] | None = None
    for attempt in range(max_attempts + 2):
        at0 = time.time()
        acc_row: dict[str, Any] = {}
        try:
            _log(f"第 {attempt + 1}/{max_attempts} 次尝试")
            if pending_retry_acc is not None:
                acc = pending_retry_acc
                pending_retry_acc = None
            else:
                if len(tried_ids) >= max_attempts:
                    break
                acc = _pick(
                    force_rotate=attempt > 0,
                    exclude_ids=set(tried_ids),
                    **({"channel": "video"} if expect == "video" else {}),
                )
            aid_cur = str(acc["id"])
            tried_ids.add(aid_cur)
            acc_row = dict(acc)
            label = _acc_label(acc_row)
            _log(f"选中账号 {label or acc_row.get('id')}（{acc_row.get('id')}）")
            cookies, expires = _renew_if_needed(
                acc, allow_relogin=aid_cur not in relogged_ids
            )
            _log("续签会话（/api/session）")
            acc_fp = None
            raw_fp = acc.get("fingerprint_json") or acc.get("fingerprint")
            if raw_fp:
                try:
                    acc_fp = raw_fp if isinstance(raw_fp, dict) else json.loads(str(raw_fp))
                except Exception:
                    acc_fp = None
            res = engine.generate(
                cookies,
                prompt,
                expect=expect,
                timeout=int(timeout),
                expires=expires,
                account_id=aid_cur,
                on_progress=on_progress,
                reference_images=reference_images or None,
                on_log=lambda m: _log(m),
                fingerprint=acc_fp,
                **(
                    {
                        "proxy": _account_proxy(acc),
                        "expected_filename": expected_filename,
                    }
                    if engine_backend() == "protocol"
                    else {}
                ),
            )
            _log(f"生成完成 · 用时 {time.time() - t0:.1f}s · 文件 {res.get('filename')}")
            attempts.append(
                {
                    "at": int(at0 * 1000),
                    "account": label,
                    "accountId": str(acc_row.get("id") or ""),
                    "ticket": "",
                    "profile": "",
                    "sid": "",
                    "region": "",
                    "status": 200,
                    "outcome": "success",
                    "ms": int((time.time() - at0) * 1000),
                    "error": "",
                }
            )
            pool_store.note_use(aid_cur)
            pool_store.reset_408(aid_cur)
            if expect == "video":
                pool_store.record_video_success(aid_cur)
            res["_engine_log"] = log_lines
            res["_engine_attempts"] = attempts
            return res, aid_cur
        except (MuseAuthError, MuseProxyError, MuseGenerationError) as exc:
            if not acc_row:
                if last_err is None or str(exc) != EMPTY_POOL_MSG:
                    last_err = exc
                break
            last_err = exc
            aid_fail = str(acc_row.get("id") or "")
            if isinstance(exc, MuseAuthError) and aid_fail and aid_fail not in relogged_ids:
                relogged_ids.add(aid_fail)
                _drop_protocol_worker_safe(aid_fail)
                try:
                    _log(f"账号 {aid_fail} 401，尝试自动重登…", "warn")
                    relog_res = relogin_account(aid_fail, force=True, verify_session=True)
                    if relog_res.get("ok") and relog_res.get("assigned", True):
                        pending_retry_acc = pool_store.get_public(aid_fail, include_secrets=True)
                        tried_ids.discard(aid_fail)
                        continue
                    cp_msg = relog_res.get("error") or relog_res.get("message") or "账号工作区不可用"
                    last_err = (
                        MuseCheckpointError(cp_msg, checkpoint_url=str(relog_res.get("checkpoint_url") or ""))
                        if relog_res.get("checkpoint_required")
                        else MuseGenerationError(cp_msg)
                    )
                    continue
                except Exception as relog_exc:
                    if isinstance(relog_exc, (MuseAuthError, MuseProxyError, MuseGenerationError)):
                        last_err = relog_exc
                    pool_store.update(aid_fail, ok=False, checked=True, last_error=str(relog_exc)[:300])
            _note_account_failure(aid_fail, exc, expect=expect)
            attempts.append(
                {
                    "at": int(at0 * 1000),
                    "account": _acc_label(acc_row) if acc_row else "",
                    "accountId": str(acc_row.get("id") or "") if acc_row else "",
                    "ticket": "",
                    "profile": "",
                    "sid": "",
                    "region": "",
                    "status": 500,
                    "outcome": "http_error",
                    "ms": int((time.time() - at0) * 1000),
                    "error": str(exc)[:300],
                }
            )
            logger.warning("%s attempt %s failed: %s", expect, attempt + 1, exc)
            continue
    raise last_err or MuseGenerationError(f"{expect} failed")


def image_response(
    prompt: str,
    res: dict[str, Any],
    *,
    size: str | None = None,
    response_format: str = "url",
    base_url: str | None = None,
) -> dict[str, Any]:
    import base64
    import os

    item: dict[str, Any] = {
        "revised_prompt": prompt,
        "url": media_url(res["filename"], base_url=base_url),
        "size": size or "auto",
        "kind": res.get("kind"),
        "bytes": res.get("size"),
    }
    if response_format == "b64_json":
        fpath = res.get("path") or media_path(res["filename"])
        with open(fpath, "rb") as f:
            item["b64_json"] = base64.b64encode(f.read()).decode()
        item.pop("url", None)
    return {"created": int(time.time()), "data": [item]}


def queue_image_task(
    *,
    prompt: str,
    api_prompt: str,
    reference_images: list[str],
    size: str | None = None,
    response_format: str = "url",
    timeout: int | None = None,
    idempotency_key: str | None = None,
    base_url: str | None = None,
) -> dict[str, Any]:
    import hashlib

    from app.muse_engine import tasks as task_store
    from fastapi.responses import JSONResponse

    if idempotency_key and len(idempotency_key) > 256:
        raise MuseGenerationError("Idempotency-Key too long")
    key_hash = (
        hashlib.sha256(idempotency_key.encode()).hexdigest() if idempotency_key else None
    )
    request_hash = hashlib.sha256(
        json.dumps(
            {"prompt": api_prompt, "references": reference_images, "size": size},
            sort_keys=True,
            ensure_ascii=False,
        ).encode()
    ).hexdigest()

    if key_hash:
        for existing in task_store.list_tasks(200):
            if existing.get("image_request_key") == key_hash:
                if existing.get("image_request_hash") != request_hash:
                    raise MuseGenerationError("Idempotency-Key reused with different request")
                return JSONResponse(
                    status_code=202,
                    content={
                        "id": existing["id"],
                        "task_id": existing["id"],
                        "object": "image.task",
                        "status": existing["status"],
                        "progress": existing.get("progress", 0),
                        "created_at": existing["created_at"],
                    },
                )

    if task_store.count_active("image") >= 8:
        raise MuseGenerationError("Image queue is full; retry later")

    task = task_store.create_task("image", prompt)
    tid = task["id"]
    task_store.update_task(
        tid,
        api_prompt=api_prompt,
        size=size,
        response_format=response_format,
        progress=0,
        image_request_key=key_hash,
        image_request_hash=request_hash,
    )
    cfg = engine_config()
    to = timeout or cfg.image_timeout

    def worker() -> None:
        timing = {"t0": time.time()}

        def _on_acquired() -> None:
            timing["t0"] = time.time()
            task_store.update_task(tid, status="processing", progress=5)

        try:
            _on_acquired()
            res, acc_id = run_generation(
                api_prompt,
                "image",
                to,
                reference_images=reference_images,
                on_progress=lambda p: task_store.update_task(tid, progress=p),
            )
            done_url = media_url(res["filename"], base_url=base_url)
            task_store.update_task(
                tid,
                status="completed",
                progress=100,
                account=acc_id,
                elapsed=round(time.time() - timing["t0"], 1),
                url=done_url,
                log=res.get("_engine_log"),
                attempts=res.get("_engine_attempts"),
                result={
                    **{k: res[k] for k in ("filename", "size", "kind") if k in res},
                    "url": done_url,
                    "path": res.get("path"),
                },
            )
            from app.call_log import finish_task_log

            finish_task_log(tid, media_urls=[done_url], status=200)
        except Exception as exc:  # noqa: BLE001
            task_store.update_task(
                tid,
                status="failed",
                error=str(exc),
                elapsed=round(time.time() - timing["t0"], 1),
            )
            from app.call_log import finish_task_log
            from app.muse_engine.quota_http import looks_like_video_quota_exhausted_text

            err_s = str(exc)
            code = 429 if looks_like_video_quota_exhausted_text(err_s) else 502
            finish_task_log(tid, status=code, error=err_s)

    threading.Thread(target=worker, daemon=True).start()
    return JSONResponse(
        status_code=202,
        content={
            "id": tid,
            "task_id": tid,
            "object": "image.task",
            "status": "queued",
            "progress": 0,
            "created_at": task["created_at"],
        },
    )


def queue_video_task(
    *,
    prompt: str,
    api_prompt: str,
    reference_images: list[str],
    timeout: int | None = None,
    base_url: str | None = None,
    previous_video_id: str | None = None,
    source_video_path: str | None = None,
    source_video_url: str | None = None,
    video_mode: str | None = None,
    concat: bool = False,
) -> dict[str, Any]:
    from app.muse_engine import tasks as task_store

    task = task_store.create_task("video", prompt)
    tid = task["id"]
    init_meta: dict[str, Any] = {"api_prompt": api_prompt, "progress": 10}
    if video_mode:
        init_meta["video_mode"] = video_mode
    if previous_video_id:
        init_meta["source_video_id"] = previous_video_id
    if source_video_url:
        init_meta["source_url"] = source_video_url
    if concat:
        init_meta["concat"] = True
    task_store.update_task(tid, **init_meta)
    cfg = engine_config()
    to = timeout or cfg.video_timeout

    def worker() -> None:
        timing = {"t0": time.time()}
        try:
            task_store.update_task(tid, status="processing", progress=15)
            res, acc_id = run_generation(
                api_prompt,
                "video",
                to,
                reference_images=reference_images,
                on_progress=lambda p: task_store.update_task(tid, progress=p),
            )
            if concat:
                result_obj = _apply_video_concat_result(
                    res,
                    source_video_path=source_video_path,
                    reference_images=reference_images,
                    base_url=base_url,
                    previous_video_id=previous_video_id,
                    source_url=source_video_url,
                )
                vurl = str(result_obj["url"])
            else:
                vurl = media_url(res["filename"], base_url=base_url)
                result_obj = {
                    "url": vurl,
                    "filename": res["filename"],
                    "bytes": res.get("size"),
                    "kind": res.get("kind"),
                    "path": res.get("path"),
                }
                if previous_video_id:
                    result_obj["source_video_id"] = previous_video_id
                if source_video_url:
                    result_obj["source_url"] = source_video_url
            extra_done: dict[str, Any] = {}
            for k in ("concatenated", "concat_mode", "concat_error", "duration_sec", "segment_url", "source_video_id", "source_url"):
                if k in result_obj and result_obj[k] is not None:
                    extra_done[k] = result_obj[k]
            task_store.update_task(
                tid,
                status="completed",
                progress=100,
                account=acc_id,
                elapsed=round(time.time() - timing["t0"], 1),
                url=vurl,
                log=res.get("_engine_log"),
                attempts=res.get("_engine_attempts"),
                video={"url": vurl},
                result=result_obj,
                **extra_done,
            )
            from app.call_log import finish_task_log

            finish_task_log(tid, media_urls=[vurl], status=200)
        except Exception as exc:  # noqa: BLE001
            task_store.update_task(
                tid,
                status="failed",
                elapsed=round(time.time() - timing["t0"], 1),
                error=str(exc),
            )
            from app.call_log import finish_task_log
            from app.muse_engine.quota_http import looks_like_video_quota_exhausted_text

            err_s = str(exc)
            code = 429 if looks_like_video_quota_exhausted_text(err_s) else 502
            finish_task_log(tid, status=code, error=err_s)

    threading.Thread(target=worker, daemon=True).start()
    resp: dict[str, Any] = {
        "id": tid,
        "task_id": tid,
        "object": "video.task",
        "status": "queued",
        "progress": 10,
        "created_at": task["created_at"],
    }
    if video_mode:
        resp["video_mode"] = video_mode
    if previous_video_id:
        resp["source_video_id"] = previous_video_id
    if concat:
        resp["concat"] = True
    return resp


def get_image_task_view(task_id: str, *, base_url: str | None = None) -> dict[str, Any] | None:
    from app.muse_engine import tasks as task_store

    task = task_store.get_task(task_id)
    if not task or task.get("kind") != "image":
        return None
    out = dict(task)
    if out.get("status") == "completed" and isinstance(out.get("result"), dict):
        fmt = out.get("response_format") or "url"
        resp = image_response(
            out.get("prompt") or "",
            out["result"],
            size=out.get("size"),
            response_format=fmt,
            base_url=base_url,
        )
        out.update(resp)
        if fmt != "b64_json" and resp.get("data"):
            top_url = resp["data"][0].get("url")
            if top_url:
                out["url"] = top_url
                out["result"] = {**out["result"], "url": top_url}
    return out


def get_video_task_view(task_id: str, *, base_url: str | None = None) -> dict[str, Any] | None:
    from app.muse_engine import tasks as task_store

    t = task_store.get_task(task_id)
    if not t:
        return None
    out = dict(t)
    status = out.get("status")
    if status in ("succeeded", "success", "done"):
        out["status"] = "completed"
    if out.get("status") == "completed":
        out["progress"] = 100
    elif out.get("status") == "processing":
        out["progress"] = max(out.get("progress", 0) or 0, 15)
    vurl = out.get("url")
    res_obj = out.get("result") if isinstance(out.get("result"), dict) else None
    if res_obj and res_obj.get("filename"):
        vurl = media_url(str(res_obj["filename"]), base_url=base_url)
        updated_res = {**res_obj, "url": vurl}
        if res_obj.get("segment_filename"):
            seg_url = media_url(str(res_obj["segment_filename"]), base_url=base_url)
            updated_res["segment_url"] = seg_url
            out["segment_url"] = seg_url
        out["result"] = updated_res
    elif not vurl and res_obj:
        vurl = res_obj.get("url")
    if vurl:
        out["url"] = vurl
        out["video"] = {"url": vurl}
    return out
