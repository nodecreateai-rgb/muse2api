"""Checkpoint 自动验证 API —— 处理 Meta 安全检查点（reCAPTCHA + 过脸）。"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.auth_admin import require_admin
from app.checkpoint_runner import process_account, scan_and_process, get_account

router = APIRouter(prefix="/checkpoint", tags=["checkpoint"])
logger = logging.getLogger("muse.checkpoint.router")


class ProcessBody(BaseModel):
    aid: str = ""
    email: str = ""
    headed: bool = False


class ScanBody(BaseModel):
    limit: int = Field(default=20, ge=1, le=100)
    headed: bool = False


@router.post("/process")
async def process_one(body: ProcessBody, request: Request):
    require_admin(request)
    acct = get_account(body.aid, body.email)
    if not acct:
        raise HTTPException(404, "账号未找到")
    return await asyncio.to_thread(process_account, acct, not body.headed)


@router.post("/scan")
async def scan(body: ScanBody, request: Request):
    require_admin(request)
    res = await asyncio.to_thread(scan_and_process, not body.headed, body.limit)
    return {"ok": True, "processed": len(res), "results": res}


@router.get("/status")
async def status(request: Request):
    require_admin(request)
    from app import pool_store
    rows = pool_store.list_raw()
    pending = []
    for r in rows:
        err = str(r.get("last_error") or "").lower()
        st = str(r.get("status") or "").lower()
        if "checkpoint" in err or st in ("checkpoint", "checkpoint_required"):
            pending.append({"id": r.get("id"), "email": r.get("email"),
                            "status": st, "error": str(r.get("last_error") or "")[:120]})
    return {"ok": True, "pending_count": len(pending), "pending": pending}
