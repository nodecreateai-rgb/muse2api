"""Pure-HTTP Muse subscription & quota check via Next-Action Server Action."""

from __future__ import annotations

import concurrent.futures
import json
import logging
import re
import threading
import time
from typing import Any

import requests

from app.muse_engine.browser_proxy import request_proxy_context
from app.muse_engine.engine import (
    MuseAuthError,
    MuseCheckpointError,
    MuseGenerationError,
    MuseProxyError,
)
from app.pool.store import is_quota_exhausted, parse_set_cookie_headers  # noqa: F401

logger = logging.getLogger("muse-proxy.quota")

_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36"
)

_QUOTA_NEXT_ACTION_ID = "406cd44441421b58cea8309747129141947de9f499"
_NEXT_ACTION_LOCK = threading.Lock()
_NEXT_ACTION_CACHE: dict[str, str] = {
    "fetchSubscriptionAction": _QUOTA_NEXT_ACTION_ID,
}
_NEXT_ACTION_FAILED_AT: dict[tuple[str, str], float] = {}
_NEXT_ACTION_FAIL_COOLDOWN_S = 60.0

_SERVER_ACTION_REF_RE = re.compile(
    r'(?:createServerReference\)\s*\(|createServerReference\s*\()\s*["\']([0-9a-f]{40,42})["\'][^)]{0,200}["\']([A-Za-z0-9_]+)["\']'
)
_NEXT_CHUNK_URL_RE = re.compile(r'/_next/static/[^"\'\s<>\\]+\.js')
_NEXT_CHUNK_REF_RE = re.compile(r'static/(?:immutable/)?chunks/[A-Za-z0-9_.-]+\.js')

_QUOTA_EXHAUSTED_PATTERNS = (
    "quota exceeded",
    "quota exhausted",
    "usage limit",
    "weekly limit reached",
    "weekly limit exceeded",
    "insufficient credits",
    "insufficient quota",
    "out of credits",
    "no credits",
    "top up",
    "额度不足",
    "额度已用尽",
    "周额度已满",
    "已达到本周上限",
    "已达上限",
)


_VIDEO_QUOTA_RE = re.compile(
    r"(?:"
    r"视频额度[^。！？!?\n]{0,30}(?:上限|限制|用尽|用完|耗尽|已满|不足|恢复|挡住|拦下|待补)|"
    r"(?:最近\s*7\s*天|7\s*天|滚动\s*24\s*小时|24\s*小时)[^。！？!?\n]{0,16}(?:上限|额度|限制)|"
    r"video\s*(?:quota|limit|generation\s*limit)|"
    r"rolling\s*(?:7[- ]?day|24[- ]?hour)[^.\n]{0,20}(?:limit|quota)|"
    r"(?:reached|hit|exceeded)\s+(?:your\s+)?(?:daily|weekly|rolling)?\s*video\s*(?:limit|quota)"
    r")",
    re.I,
)


def looks_like_quota_exhausted_text(msg: str | None) -> bool:
    """Detect runtime whole-account quota-exhaustion errors from upstream text or error payloads."""
    low = str(msg or "").strip().lower()
    if not low:
        return False
    return any(p in low for p in _QUOTA_EXHAUSTED_PATTERNS)


def looks_like_video_quota_exhausted_text(msg: str | None) -> bool:
    """Detect video-channel rolling 7d/24h quota exhaustion without disabling chat/image."""
    text = str(msg or "").strip()
    if not text:
        return False
    return bool(_VIDEO_QUOTA_RE.search(text))


def _cookies_header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in (cookies or {}).items() if v is not None and v != "")


def _is_action_not_found_response(resp: Any) -> bool:
    return resp.status_code == 409 or (resp.headers or {}).get("x-nextjs-action-not-found") == "1"


def get_next_action_id(action_name: str, default: str = "") -> str:
    with _NEXT_ACTION_LOCK:
        return _NEXT_ACTION_CACHE.get(action_name) or default or _QUOTA_NEXT_ACTION_ID


def _take_raw_headers(raw_hdrs: Any) -> list[str]:
    if raw_hdrs is None:
        return []
    for getter in ("getlist", "get_list", "get_all"):
        fn = getattr(raw_hdrs, getter, None)
        if callable(fn):
            try:
                vals = list(fn("Set-Cookie") or ())
                if vals:
                    return vals
                vals = list(fn("set-cookie") or ())
                if vals:
                    return vals
            except Exception:
                pass
    multi = getattr(raw_hdrs, "multi_items", None)
    if callable(multi):
        try:
            return [v for k, v in multi() if str(k).lower() == "set-cookie"]
        except Exception:
            pass
    return []


def _merge_response_cookies(
    cookies: dict[str, str],
    expires: dict[str, Any] | None,
    resp: Any,
) -> tuple[dict[str, str], dict[str, Any], bool]:
    cur_cookies = dict(cookies or {})
    cur_exp = dict(expires or {})
    before = (dict(cur_cookies), dict(cur_exp))

    raw_headers = _take_raw_headers(getattr(getattr(resp, "raw", None), "headers", None))
    if not raw_headers:
        raw_headers = _take_raw_headers(getattr(resp, "headers", None))
    if not raw_headers and getattr(resp, "headers", None):
        sc = resp.headers.get("set-cookie") or resp.headers.get("Set-Cookie")
        if sc:
            raw_headers = [sc]
    if raw_headers:
        updates, deleted, exps = parse_set_cookie_headers(raw_headers)
        for k in deleted:
            cur_cookies.pop(k, None)
            cur_exp.pop(k, None)
        cur_cookies.update(updates)
        cur_exp.update(exps)

    for c in getattr(resp, "cookies", ()) or ():
        name = getattr(c, "name", None)
        if not name:
            continue
        val = getattr(c, "value", None)
        if val is not None:
            cur_cookies[name] = str(val)
        cexp = getattr(c, "expires", None)
        if cexp is not None:
            cur_exp[name] = int(cexp)

    changed = cur_cookies != before[0] or cur_exp != before[1]
    return cur_cookies, cur_exp, changed


def _discover_next_action_id(
    action_name: str,
    *,
    stale_id: str,
    cookies: dict[str, str],
    proxy: dict[str, Any] | None = None,
    page_path: str = "/thread/new",
    timeout: float = 15.0,
    max_depth: int = 2,
) -> str | None:
    """Discover a rotated Next.js Server Action ID from muse.ai JS chunks."""
    with _NEXT_ACTION_LOCK:
        global _QUOTA_NEXT_ACTION_ID
        cached = _NEXT_ACTION_CACHE.get(action_name)
        if cached and cached != stale_id:
            return cached
        last_fail = _NEXT_ACTION_FAILED_AT.get((action_name, stale_id), 0.0)
        if time.time() - last_fail < _NEXT_ACTION_FAIL_COOLDOWN_S:
            return None

        sess = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=12, pool_maxsize=12)
        sess.mount("https://", adapter)
        try:
            with request_proxy_context(proxy) as proxy_options:
                r_page = sess.get(
                    f"https://muse.ai{page_path}",
                    headers={"Cookie": _cookies_header(cookies), "User-Agent": _USER_AGENT},
                    timeout=timeout,
                    allow_redirects=False,
                    **proxy_options,
                )
                if r_page.status_code in (401,):
                    raise MuseAuthError(f"Next-Action discovery HTTP {r_page.status_code} ({page_path})")
                if r_page.status_code != 200:
                    _NEXT_ACTION_FAILED_AT[(action_name, stale_id)] = time.time()
                    return None
                seed_html = r_page.text

                current_urls = sorted(set(_NEXT_CHUNK_URL_RE.findall(seed_html)))
                seen = set(current_urls)
                discovered: dict[str, str] = {}
                disc_lock = threading.Lock()
                stop_ev = threading.Event()
                chunk_timeout = min(10.0, timeout)

                for depth in range(max_depth):
                    if not current_urls or stop_ev.is_set():
                        break
                    next_urls: list[str] = []

                    def _scan_chunk(chunk_url: str) -> None:
                        if stop_ev.is_set():
                            return
                        try:
                            rc = sess.get(
                                f"https://muse.ai{chunk_url}",
                                headers={"User-Agent": _USER_AGENT},
                                timeout=chunk_timeout,
                                **proxy_options,
                            )
                        except Exception:
                            return
                        if rc.status_code != 200:
                            return
                        txt = rc.text
                        matches = _SERVER_ACTION_REF_RE.findall(txt)
                        refs: list[str] = []
                        if not stop_ev.is_set() and depth + 1 < max_depth:
                            refs = _NEXT_CHUNK_REF_RE.findall(txt)
                        with disc_lock:
                            for h_val, a_name in matches:
                                discovered[a_name] = h_val
                                if a_name == action_name:
                                    stop_ev.set()
                            if not stop_ev.is_set():
                                for ref in refs:
                                    full_ref = "/_next/" + ref
                                    if full_ref not in seen:
                                        seen.add(full_ref)
                                        next_urls.append(full_ref)

                    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
                        list(ex.map(_scan_chunk, current_urls))
                    current_urls = next_urls

            for a_name, h_val in discovered.items():
                if a_name == action_name or a_name in _NEXT_ACTION_CACHE:
                    _NEXT_ACTION_CACHE[a_name] = h_val
                    if a_name == "fetchSubscriptionAction":
                        _QUOTA_NEXT_ACTION_ID = h_val

            new_id = discovered.get(action_name)
            if new_id and new_id != stale_id:
                _NEXT_ACTION_FAILED_AT.pop((action_name, stale_id), None)
                logger.info("Discovered rotated Next-Action ID for %s: %s -> %s", action_name, stale_id, new_id)
                return new_id

            _NEXT_ACTION_FAILED_AT[(action_name, stale_id)] = time.time()
            logger.warning("Failed to discover new Next-Action ID for %s (stale=%s)", action_name, stale_id)
            return None
        finally:
            sess.close()


def _parse_rsc_quota(body_text: str) -> dict[str, Any]:
    sub: dict[str, Any] | None = None
    action_err = ""
    for line in (body_text or "").splitlines():
        if ":" not in line:
            continue
        _, payload_str = line.split(":", 1)
        try:
            obj = json.loads(payload_str)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            if "subscription" in obj and isinstance(obj.get("subscription"), dict) and obj["subscription"]:
                sub = obj["subscription"]
                break
            if obj.get("success") is False and obj.get("error"):
                action_err = str(obj.get("error"))

    if not sub:
        msg = f"Quota action failed: {action_err}" if action_err else "Quota payload not found in Next-Action response"
        raise MuseGenerationError(msg)

    usage = sub.get("usage") if isinstance(sub.get("usage"), dict) else {}
    tier = sub.get("tier") if isinstance(sub.get("tier"), dict) else {}
    topup_total = sub.get("topupTotal") or 0
    topup_bal = sub.get("topupBalance") or 0
    extra_pct: int | None = None
    if isinstance(topup_total, (int, float)) and topup_total > 0 and isinstance(topup_bal, (int, float)):
        extra_pct = max(0, min(100, round((1 - (float(topup_bal) / float(topup_total))) * 100)))

    weekly_pct = usage.get("percentUsed")
    plan = str(tier.get("name") or sub.get("usageRowLabel") or "Unknown").strip()
    weekly_reset = str(sub.get("statusSubtitle") or "").strip()
    topup_label = str(sub.get("topupRowValueLabel") or "").strip()

    out: dict[str, Any] = {
        "found": True,
        "plan": plan,
        "weekly_used_pct": weekly_pct,
        "weekly_pct": weekly_pct,
        "weekly_reset": weekly_reset,
        "checked_at": time.time(),
        "source": "http",
    }
    if usage.get("resetsAt"):
        out["resets_at"] = usage.get("resetsAt")
    if topup_total or topup_bal:
        out["topup_balance"] = topup_bal
        out["topup_total"] = topup_total
    if extra_pct is not None:
        out["extra_used_pct"] = extra_pct
        out["extra_pct"] = extra_pct
    if topup_label:
        out["extra_left"] = topup_label
        out["extra_remaining"] = topup_label
    return out


def fetch_quota_with_cookies(
    cookies: dict[str, str],
    expires: dict[str, Any] | None = None,
    *,
    proxy: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> tuple[dict[str, Any], dict[str, str], dict[str, Any], bool]:
    """Fetch subscription/usage quota via muse.ai Next-Action and return any rotated cookies."""
    if not (cookies or {}).get("hatch_sess"):
        raise MuseAuthError("missing_hatch_sess")

    def _post_quota(aid: str, proxy_options: dict[str, Any]) -> requests.Response:
        headers = {
            "Cookie": _cookies_header(cookies),
            "User-Agent": _USER_AGENT,
            "Origin": "https://muse.ai",
            "Referer": "https://muse.ai/thread/new",
            "next-action": aid,
            "Accept": "text/x-component",
            "Content-Type": "text/plain;charset=UTF-8",
            "sec-fetch-site": "same-origin",
            "sec-fetch-mode": "cors",
            "sec-fetch-dest": "empty",
        }
        try:
            return requests.post(
                "https://muse.ai/thread/new",
                headers=headers,
                data=json.dumps([{"includeAgreement": True}]),
                timeout=timeout,
                allow_redirects=False,
                **proxy_options,
            )
        except requests.RequestException as exc:
            if proxy:
                raise MuseProxyError(
                    f"账号代理额度查询失败 ({type(exc).__name__})；请检查代理连接，未回退直连"
                ) from None
            raise MuseGenerationError(f"额度查询网络请求失败 ({type(exc).__name__})") from None

    with request_proxy_context(proxy) as proxy_options:
        action_id = get_next_action_id("fetchSubscriptionAction", _QUOTA_NEXT_ACTION_ID)
        resp = _post_quota(action_id, proxy_options)
        if _is_action_not_found_response(resp):
            new_id = _discover_next_action_id(
                "fetchSubscriptionAction",
                stale_id=action_id,
                cookies=cookies,
                proxy=proxy,
                page_path="/thread/new",
                timeout=timeout,
                max_depth=2,
            )
            if new_id:
                resp = _post_quota(new_id, proxy_options)

    if resp.status_code == 407 and proxy:
        raise MuseProxyError("账号代理认证失败 (HTTP 407)，请检查代理用户名和密码")
    if resp.status_code == 401:
        raise MuseAuthError("Quota check HTTP 401 (session expired)")
    if resp.status_code in (301, 302, 303, 307, 308):
        loc = str((resp.headers or {}).get("location") or "")
        if "login" in loc.lower() or "auth" in loc.lower():
            raise MuseAuthError("Quota check redirected to login (session expired)")
        raise MuseGenerationError(f"Quota check unexpected redirect HTTP {resp.status_code}")
    if resp.status_code == 403:
        try:
            body_json = resp.json()
        except Exception:
            body_json = {}
        if isinstance(body_json, dict) and (
            body_json.get("type") == "checkpointRequired" or "checkpoint" in str(body_json).lower()
        ):
            raise MuseCheckpointError("账号触发安全检查点 (HTTP 403)", checkpoint_url=str(body_json.get("url") or ""))
        raise MuseGenerationError("Quota check HTTP 403 (访问被拒，请检查出口 IP)")
    if _is_action_not_found_response(resp):
        raise MuseGenerationError(f"Quota check HTTP {resp.status_code} (Next-Action ID unavailable)")
    if resp.status_code != 200:
        raise MuseGenerationError(f"Quota check HTTP {resp.status_code}")

    quota = _parse_rsc_quota(resp.text)
    merged_cookies, merged_exp, changed = _merge_response_cookies(cookies, expires, resp)
    return quota, merged_cookies, merged_exp, changed


def fetch_quota_http(
    cookies: dict[str, str],
    *,
    proxy: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Fetch subscription & weekly/topup quota via pure HTTP Next-Action call."""
    quota, _, _, _ = fetch_quota_with_cookies(cookies, None, proxy=proxy, timeout=timeout)
    return quota
