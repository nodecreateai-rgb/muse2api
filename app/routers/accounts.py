"""Accounts pool — local SQLite authority (plan §12 P1). Cookie ciphertext never echoed."""

from __future__ import annotations

import asyncio
import csv
import io
import logging
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from app.auth_admin import require_admin
from app.pool import store as pool_store
from app.signup import store as signup_store
from app.signup.fingerprint import fingerprint_label_zh

logger = logging.getLogger("muse-proxy.accounts")

router = APIRouter(prefix="/accounts", tags=["accounts"])


def _enrich_fp(item: dict[str, Any]) -> dict[str, Any]:
    fp = item.get("fingerprint")
    if isinstance(fp, dict):
        pid = fp.get("profile_id") or ""
        label = fingerprint_label_zh(pid) if pid else ""
        ua = (fp.get("user_agent") or fp.get("ua") or "")[:80]
        item["fingerprint_profile"] = pid or None
        item["fingerprint_label"] = label or None
        item["fingerprint_summary"] = label or (ua[:40] + "…" if ua else ("已记录" if fp else ""))
        if "fingerprint_text" not in item:
            import json as _json

            item["fingerprint_text"] = _json.dumps(fp, ensure_ascii=False, indent=2)
    else:
        item.setdefault("fingerprint_summary", "")
        item.setdefault("fingerprint_text", "")
    item["fingerprint_readonly"] = True
    return item


def parse_import_lines(text: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        label = ""
        body = line
        if "----" in line:
            head, tail = line.split("----", 1)
            if "=" not in head.strip() or "hatch_" in tail or ";" in tail or "=" in tail:
                label, body = head.strip(), tail.strip()
        elif "|" in line:
            head, tail = line.split("|", 1)
            if "=" not in head:
                label, body = head.strip(), tail.strip()
        if not body.strip():
            continue
        out.append((label, body.strip()))
    return out


@router.get("")
async def list_accounts(
    request: Request,
    status: str = Query(default="all"),
    q: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    size: int | None = Query(default=None, ge=1, le=200),
):
    require_admin(request)
    if size is not None:
        page_size = size
    accounts = [_enrich_fp(a) for a in pool_store.list_public(status=status, q=q)]
    total = len(accounts)
    pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, pages)
    offset = (page - 1) * page_size
    items = accounts[offset : offset + page_size]
    return {
        "ok": True,
        "items": items,
        "page": page,
        "page_size": page_size,
        "total": total,
        "pages": pages,
        "stats": pool_store.stats(),
        "source": "local",
    }


@router.get("/export")
async def export_accounts(
    request: Request,
    all: int = Query(default=1),
    ids: str = Query(default=""),
):
    require_admin(request)
    rows = pool_store.list_public()
    id_set = {x.strip() for x in ids.split(",") if x.strip()} if ids else set()
    if id_set:
        rows = [r for r in rows if str(r.get("id")) in id_set]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(
        [
            "id",
            "label",
            "email",
            "enabled",
            "status",
            "ok",
            "expires_at",
            "cookie_count",
            "last_used",
            "note",
            "use_count",
        ]
    )
    for r in rows:
        w.writerow(
            [
                r.get("id"),
                r.get("label"),
                r.get("email"),
                r.get("enabled"),
                r.get("status"),
                r.get("ok"),
                r.get("expires_at"),
                r.get("cookie_count"),
                r.get("last_used"),
                r.get("note"),
                r.get("use_count"),
            ]
        )
    return PlainTextResponse(
        buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="accounts-export.csv"'},
    )


class ImportBody(BaseModel):
    text: str = ""
    replace: bool = False
    batch: str | None = None
    cookie_header: str | None = None
    cookies: dict[str, str] | None = None
    label: str = ""
    email: str = ""
    name: str = ""
    note: str = ""


@router.post("/import")
async def import_accounts(body: ImportBody, request: Request):
    require_admin(request)
    text = body.text or body.batch or ""
    pairs = parse_import_lines(text) if text.strip() else []
    if not pairs and (body.cookie_header or body.cookies):
        header = body.cookie_header or pool_store.cookie_header_from_dict(body.cookies or {})
        pairs = [(body.label or body.email or "", header)]
    if not pairs:
        raise HTTPException(
            status_code=400, detail={"error": "empty_import", "message": "无有效 Cookie 行"}
        )
    logger.info("accounts import lines=%s replace=%s", len(pairs), body.replace)
    result = pool_store.import_batch(pairs, replace=bool(body.replace))
    # optional name/email on single import
    if len(result.get("added") or []) == 1 and (body.email or body.name or body.note):
        aid = (result["added"][0] or {}).get("id")
        if aid:
            pool_store.update(
                str(aid),
                email=body.email or None,
                name=body.name or None,
                note=body.note or None,
            )
    return {
        "ok": True,
        "added": result.get("count") or 0,
        "duplicate": 0,
        "total": pool_store.stats().get("total"),
        "essential_missing": result.get("essential_missing"),
        "warning": result.get("warning") or "",
        "source": "local",
    }


class BatchBody(BaseModel):
    ids: list[str] = Field(default_factory=list)
    action: Literal[
        "enable",
        "disable",
        "delete",
        "check",
        "reset",
        "credits",
        "relogin",
        "keepalive",
        "clear_video_cooldown",
        "reset_vm",
    ] = "enable"
    all: bool = False


@router.post("/batch")
async def batch_accounts(body: BatchBody, request: Request):
    require_admin(request)
    ids = [str(x) for x in (body.ids or []) if str(x).strip()]
    if body.all and not ids:
        ids = [str(a["id"]) for a in pool_store.list_raw() if a.get("id")]
    if not ids:
        return {"ok": True, "affected": 0, "valid": 0, "invalid": 0, "failed": 0, "relogged": 0}

    from app.muse_engine.service import (
        keepalive_account,
        quota as engine_quota,
        relogin_account,
        reset_account_vm,
        test_account_session,
    )

    affected = valid = invalid = failed = relogged = 0
    for aid in ids:
        try:
            if body.action == "enable":
                pool_store.update(aid, enabled=True)
                affected += 1
            elif body.action == "disable":
                pool_store.update(aid, enabled=False)
                affected += 1
            elif body.action == "delete":
                pool_store.delete(aid)
                affected += 1
            elif body.action == "clear_video_cooldown":
                pool_store.clear_video_cooldown(aid)
                affected += 1
                valid += 1
            elif body.action == "reset_vm":
                r = await asyncio.to_thread(reset_account_vm, aid)
                affected += 1
                if r.get("ok"):
                    valid += 1
                else:
                    invalid += 1
            elif body.action == "credits":
                q = await asyncio.to_thread(engine_quota, aid)
                affected += 1
                if isinstance(q, dict) and q.get("found"):
                    valid += 1
                else:
                    invalid += 1
            elif body.action in ("check", "reset"):
                if body.action == "reset":
                    pool_store.clear_all_cooldowns(aid)
                r = await asyncio.to_thread(test_account_session, aid)
                affected += 1
                if r.get("ok"):
                    valid += 1
                    if r.get("relogged"):
                        relogged += 1
                else:
                    invalid += 1
            elif body.action == "keepalive":
                r = await asyncio.to_thread(keepalive_account, aid)
                affected += 1
                if r.get("ok"):
                    valid += 1
                    if r.get("relogged"):
                        relogged += 1
                else:
                    invalid += 1
            elif body.action == "relogin":
                r = await asyncio.to_thread(relogin_account, aid, force=True, verify_session=True)
                affected += 1
                if r.get("ok"):
                    valid += 1
                    relogged += 1
                else:
                    invalid += 1
        except Exception:  # noqa: BLE001
            failed += 1
    return {
        "ok": True,
        "affected": affected,
        "valid": valid,
        "invalid": invalid,
        "failed": failed,
        "relogged": relogged,
        "action": body.action,
    }


@router.get("/{aid}")
async def get_account(aid: str, request: Request):
    require_admin(request)
    item = pool_store.get_public(aid, include_secrets=True)
    if not item:
        raise HTTPException(status_code=404, detail={"error": "not_found"})
    item = _enrich_fp(item)
    mat = pool_store.get_login_material(aid)
    if not item.get("password") and mat.get("password"):
        item["password"] = mat["password"]
        item["has_password"] = True
    item["can_relogin"] = bool(mat.get("can_relogin"))
    item["mail_ready"] = bool(mat.get("mail_ready"))
    item["has_cookies"] = bool(item.get("cookie_count"))
    item["cookie"] = ""  # paste to replace; no echo
    item["account"] = item.get("email") or item.get("account") or item.get("label")
    # strip raw cookies from response
    item.pop("cookies", None)
    item.pop("cookies_exp", None)
    item.pop("cookie_header", None)
    return {"ok": True, "item": item}


class PatchBody(BaseModel):
    label: str | None = None
    name: str | None = None
    email: str | None = None
    note: str | None = None
    enabled: bool | None = None
    password: str | None = None
    cookie: str | None = None
    cookie_header: str | None = None
    proxy: dict[str, Any] | None = None
    fingerprint: Any | None = None
    fingerprint_text: str | None = None
    fingerprint_profile: str | None = None


@router.patch("/{aid}")
async def patch_account(aid: str, body: PatchBody, request: Request):
    require_admin(request)
    if body.fingerprint is not None or body.fingerprint_text is not None or body.fingerprint_profile is not None:
        logger.info("accounts patch ignored fingerprint edit id=%s", aid)
    if not pool_store.get(aid):
        raise HTTPException(status_code=404, detail={"error": "not_found"})
    cookie_text = (body.cookie or body.cookie_header or "").strip()
    try:
        item = pool_store.update(
            aid,
            label=body.label,
            email=body.email.strip() if body.email is not None else None,
            name=body.name,
            note=body.note,
            enabled=body.enabled,
            password=body.password,
            cookie_header=cookie_text or None,
            proxy=body.proxy,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": str(exc)}) from exc
    # sync password/name to signup item if linked
    row = pool_store.get(aid) or {}
    sid = row.get("signup_item_id")
    if sid and body.password is not None:
        try:
            signup_store.merge_secret(sid, {"muse_login_password": body.password})
        except Exception as exc:  # noqa: BLE001
            logger.warning("sync signup password failed: %s", exc)
    if sid and body.name is not None:
        try:
            srow = signup_store.get_item(sid)
            if srow:
                import json as _json

                prof = {}
                try:
                    prof = _json.loads(srow.get("profile_json") or "{}")
                except Exception:
                    prof = {}
                parts = (body.name or "").strip().split(None, 1)
                if parts:
                    prof["first_name"] = parts[0]
                    prof["last_name"] = parts[1] if len(parts) > 1 else prof.get("last_name") or ""
                prof["display_name"] = body.name
                signup_store.update_item(
                    sid, profile_json=_json.dumps(prof, ensure_ascii=False)
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("sync signup name failed: %s", exc)
    return {"ok": True, "item": _enrich_fp(item or {})}


@router.delete("/{aid}")
async def delete_one(aid: str, request: Request):
    require_admin(request)
    if not pool_store.delete(aid):
        raise HTTPException(status_code=404, detail={"error": "not_found"})
    return {"ok": True, "deleted": aid}


@router.post("/quota")
async def refresh_all_quotas(request: Request):
    """Refresh HTTP usage quota across all enabled accounts (skipping checkpointed accounts)."""
    require_admin(request)
    from app.muse_engine.service import quota as engine_quota

    rows = [
        r
        for r in pool_store.list_raw()
        if r.get("enabled", 1) and "checkpoint" not in str(r.get("last_error") or "").lower()
    ]
    results: list[dict[str, Any]] = []
    refreshed = 0
    failed = 0
    for row in rows:
        aid = str(row["id"])
        try:
            q = await asyncio.to_thread(engine_quota, aid)
            ok = bool(isinstance(q, dict) and q.get("found"))
            if ok:
                refreshed += 1
            else:
                failed += 1
            results.append({"id": aid, "ok": ok, "quota": q})
        except Exception as exc:  # noqa: BLE001
            failed += 1
            results.append({"id": aid, "ok": False, "error": str(exc)[:200]})
    return {"ok": True, "refreshed": refreshed, "failed": failed, "results": results}


@router.post("/{aid}/quota")
async def account_quota(aid: str, request: Request):
    require_admin(request)
    if not pool_store.get(aid):
        raise HTTPException(status_code=404, detail={"error": "not_found"})
    pub = pool_store.get_public(aid) or {}
    cached = pub.get("quota")
    try:
        from app.muse_engine.service import quota as engine_quota

        q = await asyncio.to_thread(engine_quota, aid)
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)[:300] or type(exc).__name__
        cached_found = bool(isinstance(cached, dict) and cached.get("found"))
        return {
            "ok": True,
            "id": aid,
            "found": cached_found,
            "plan": cached.get("plan") if isinstance(cached, dict) else None,
            "weekly_used_pct": cached.get("weekly_used_pct") if isinstance(cached, dict) else None,
            "quota": cached,
            "cached": True,
            "error": msg,
            "message": ("实时额度读取失败，返回缓存：" if cached_found else "额度读取失败：") + msg,
        }
    found = bool(isinstance(q, dict) and q.get("found"))
    return {
        "ok": True,
        "id": aid,
        "found": found,
        "plan": q.get("plan") if isinstance(q, dict) else None,
        "weekly_used_pct": q.get("weekly_used_pct") if isinstance(q, dict) else None,
        "quota": q,
        "cached": False,
        "message": "" if found else "未读到有效用量",
    }


@router.post("/{aid}/check")
async def check_account(aid: str, request: Request):
    require_admin(request)
    if not pool_store.get(aid):
        raise HTTPException(status_code=404, detail={"error": "not_found"})
    from app.muse_engine.service import test_account_session

    result = await asyncio.to_thread(test_account_session, aid)
    out = {
        k: v
        for k, v in result.items()
        if k not in ("cookies", "cookies_exp", "session")
    }
    return {"ok": bool(out.get("ok")), **out}


@router.post("/{aid}/relogin")
async def relogin_one(aid: str, request: Request):
    require_admin(request)
    if not pool_store.get(aid):
        raise HTTPException(status_code=404, detail={"error": "not_found"})
    from app.muse_engine.service import relogin_account

    try:
        result = await asyncio.to_thread(
            relogin_account, aid, force=True, verify_session=True
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:300]}
    out = {
        k: v
        for k, v in result.items()
        if k not in ("cookies", "cookies_exp", "session")
    }
    return {"ok": bool(result.get("ok")), **out}


@router.post("/{aid}/clear-video-cooldown")
async def clear_account_video_cooldown(aid: str, request: Request):
    require_admin(request)
    if not pool_store.get(aid):
        raise HTTPException(status_code=404, detail={"error": "not_found"})
    pool_store.clear_video_cooldown(aid)
    return {"ok": True, "id": aid, "message": "已解除视频冷却"}


@router.post("/{aid}/reset-vm")
async def reset_account_vm_endpoint(aid: str, request: Request):
    require_admin(request)
    if not pool_store.get(aid):
        raise HTTPException(status_code=404, detail={"error": "not_found"})
    from app.muse_engine.service import reset_account_vm

    try:
        result = await asyncio.to_thread(reset_account_vm, aid)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "id": aid, "error": str(exc)[:300]}
    return result


@router.post("/{aid}/cookies")
async def set_cookies(aid: str, request: Request):
    require_admin(request)
    if not pool_store.get(aid):
        raise HTTPException(status_code=404, detail={"error": "not_found"})
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail={"error": "bad_body"})
    header = body.get("cookie_header") or body.get("cookie") or ""
    cookies = body.get("cookies") if isinstance(body.get("cookies"), dict) else None
    if not header and not cookies:
        raise HTTPException(status_code=400, detail={"error": "empty_cookies"})
    try:
        pool_store.update(aid, cookie_header=header or None, cookies=cookies)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": str(exc)}) from exc
    return {"ok": True, "id": aid}
