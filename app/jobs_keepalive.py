"""Local pool keepalive / renew / quota (muse.ai session + vm wake). No 19080."""

from __future__ import annotations

import asyncio
import datetime as _dt
import json
import logging
import time
import uuid
from typing import Any

from app.config import get_settings
from app.db import get_db
from app.muse_engine import service as engine
from app.pool import store as pool_store

_jobs: dict[str, dict[str, Any]] = {}
_logs: dict[str, list[dict[str, Any]]] = {}
_lock = asyncio.Lock()
_runner: asyncio.Task | None = None
_sched: asyncio.Task | None = None
_stop = False
_SUPPORTED_ACTIONS = ("keepalive", "renew", "relogin", "test", "quota")


def _utc_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _parse_ts(raw: Any) -> float | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            return _dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
        dt = _dt.datetime.strptime(s[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
        return dt.replace(tzinfo=_dt.timezone.utc).timestamp()
    except Exception:
        return None


def _db_upsert_job(job: dict[str, Any]) -> None:
    try:
        now = _utc_iso()
        finished = now if job.get("status") in ("done", "error", "stopped") else None
        done = int(job.get("ok") or 0) + int(job.get("fail") or 0)
        with get_db() as conn:
            conn.execute(
                """INSERT INTO keepalive_jobs(
                    id, action, scope, account_ids, status, total, done,
                    ok_count, fail_count, stop_requested, message,
                    created_at, updated_at, finished_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                    status=excluded.status,
                    total=excluded.total,
                    done=excluded.done,
                    ok_count=excluded.ok_count,
                    fail_count=excluded.fail_count,
                    stop_requested=excluded.stop_requested,
                    message=excluded.message,
                    updated_at=excluded.updated_at,
                    finished_at=COALESCE(excluded.finished_at, keepalive_jobs.finished_at)
                """,
                (
                    job["id"],
                    job.get("action") or "keepalive",
                    job.get("scope") or "all",
                    json.dumps(job.get("account_ids") or []),
                    job.get("status") or "queued",
                    int(job.get("total") or 0),
                    done,
                    int(job.get("ok") or 0),
                    int(job.get("fail") or 0),
                    1 if _stop else 0,
                    str(job.get("message") or ""),
                    now,
                    now,
                    finished,
                ),
            )
    except Exception:
        pass


def request_stop() -> dict[str, Any]:
    """Ask the running keepalive job to finish after the current account."""
    global _stop
    _stop = True
    for job in _jobs.values():
        if job.get("status") == "running":
            job["status"] = "stopping"
            _db_upsert_job(job)
    return {"ok": True, "stopping": True}


def get_job(job_id: str) -> dict[str, Any] | None:
    j = _jobs.get(job_id)
    if j:
        return dict(j)
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT * FROM keepalive_jobs WHERE id=?", (job_id,)
            ).fetchone()
        if row:
            d = dict(row)
            d["ok"] = d.get("ok_count", 0)
            d["fail"] = d.get("fail_count", 0)
            return d
    except Exception:
        pass
    return None


def list_logs(job_id: str, limit: int = 200) -> list[dict[str, Any]]:
    rows = _logs.get(job_id)
    if rows:
        return list(rows[-limit:])
    try:
        with get_db() as conn:
            db_rows = conn.execute(
                "SELECT account_id, level, message, created_at FROM keepalive_logs "
                "WHERE job_id=? ORDER BY id DESC LIMIT ?",
                (job_id, limit),
            ).fetchall()
        return [
            {
                "ts": int(_parse_ts(r["created_at"]) or 0),
                "level": r["level"],
                "message": r["message"],
                "account_id": r["account_id"],
            }
            for r in reversed(db_rows)
        ]
    except Exception:
        return []


def _append(job_id: str, level: str, message: str, **extra: Any) -> None:
    row = {"ts": int(time.time()), "level": level, "message": message, **extra}
    _logs.setdefault(job_id, []).append(row)
    job = _jobs.get(job_id)
    if job is not None:
        job["updated_at"] = int(time.time())
        job["message"] = message[:240]
    try:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO keepalive_logs(job_id, account_id, level, message, created_at) "
                "VALUES (?,?,?,?,?)",
                (job_id, extra.get("account_id"), level, str(message)[:500], _utc_iso()),
            )
    except Exception:
        pass


async def start_job(
    action: str,
    *,
    scope: str = "all",
    account_ids: list[str] | None = None,
) -> dict[str, Any]:
    action = (action or "keepalive").strip().lower()
    if action not in _SUPPORTED_ACTIONS:
        raise ValueError(f"unsupported action: {action}")
    async with _lock:
        for j in _jobs.values():
            if j.get("status") == "running":
                raise RuntimeError("keepalive job already running")
        jid = uuid.uuid4().hex[:12]
        now = int(time.time())
        job = {
            "id": jid,
            "action": action,
            "scope": scope,
            "account_ids": list(account_ids or []),
            "status": "queued",
            "ok": 0,
            "fail": 0,
            "total": 0,
            "message": "",
            "created_at": now,
            "updated_at": now,
            "backend": "local",
        }
        _jobs[jid] = job
        _logs[jid] = []
        _db_upsert_job(job)
        global _runner
        _runner = asyncio.create_task(_run(jid))
        return dict(job)


def _targets(scope: str, account_ids: list[str]) -> list[str]:
    if account_ids:
        return [str(a) for a in account_ids]
    rows = [r for r in pool_store.list_public(status="all") if r.get("enabled")]
    if scope == "dead":
        rows = [r for r in rows if not r.get("ok")]
    elif scope == "expiring":
        now = int(time.time())
        rows = [
            r
            for r in rows
            if r.get("expires_at") and int(r["expires_at"]) - now < 12 * 3600
        ]
    return [str(r["id"]) for r in rows]


async def _run(job_id: str) -> None:
    global _stop
    _stop = False
    job = _jobs[job_id]
    job["status"] = "running"
    _db_upsert_job(job)
    try:
        action = job["action"]
        ids = _targets(job.get("scope") or "all", job.get("account_ids") or [])
        job["total"] = len(ids)
        _append(job_id, "info", f"local {action}: {len(ids)} account(s)")
        _db_upsert_job(job)
        for aid in ids:
            if _stop:
                job["status"] = "stopped"
                _append(job_id, "warn", "已停止")
                _db_upsert_job(job)
                return
            try:
                result = await asyncio.to_thread(_run_one_local, action, aid)
                if result.get("ok"):
                    job["ok"] = int(job.get("ok") or 0) + 1
                    suffix = " (relogged)" if result.get("relogged") else ""
                    _append(
                        job_id,
                        "ok",
                        f"{aid}: ok{suffix}",
                        account_id=aid,
                        detail=result,
                    )
                else:
                    job["fail"] = int(job.get("fail") or 0) + 1
                    _append(
                        job_id,
                        "error",
                        f"{aid}: {result.get('error') or 'fail'}",
                        account_id=aid,
                        detail=result,
                    )
            except Exception as exc:  # noqa: BLE001
                job["fail"] = int(job.get("fail") or 0) + 1
                _append(job_id, "error", f"{aid}: {exc}", account_id=aid)
            _db_upsert_job(job)
            await asyncio.sleep(0.05)
        job["status"] = "done"
        _append(
            job_id,
            "info",
            f"done ok={job['ok']} fail={job['fail']} total={job['total']}",
        )
    except Exception as exc:  # noqa: BLE001
        job["status"] = "error"
        _append(job_id, "error", f"job failed: {exc}")
    finally:
        job["updated_at"] = int(time.time())
        _db_upsert_job(job)


def _run_one_local(action: str, aid: str) -> dict[str, Any]:
    """session renew / relogin / test / quota; write real Cookie expires only."""
    if action == "quota":
        try:
            q = engine.quota(aid)
            credits = None
            if isinstance(q, dict):
                credits = q.get("credits")
                if credits is None:
                    credits = q.get("weekly_used_pct")
                if credits is None and isinstance(q.get("data"), dict):
                    credits = q["data"].get("credits")
            ok = bool(isinstance(q, dict) and (q.get("found") or credits is not None))
            return {"ok": ok, "credits": credits, "quota": q}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)[:300]}

    if action == "test":
        try:
            result = engine.test_account_session(aid)
            row = pool_store.get(aid) or {}
            return {
                "ok": bool(result.get("ok")),
                "status": result.get("status"),
                "vm_state": result.get("vm_state"),
                "relogged": bool(result.get("relogged")),
                "error": result.get("error") or "",
                "expires_at": row.get("expires_at"),
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)[:300]}

    if action == "relogin":
        try:
            result = engine.relogin_account(aid, force=True, verify_session=True)
            row = pool_store.get(aid) or {}
            return {
                "ok": bool(result.get("ok")),
                "status": result.get("status"),
                "vm_state": result.get("vm_state"),
                "relogged": bool(result.get("relogged", True)),
                "method": result.get("method") or "",
                "checkpoint_required": bool(result.get("checkpoint_required")),
                "error": result.get("error") or result.get("message") or "",
                "expires_at": row.get("expires_at"),
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)[:300]}

    # keepalive / renew → /api/session?vm_state=live（401 自动密码/OTP 重登）
    try:
        result = engine.keepalive_account(aid)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:300]}
    row = pool_store.get(aid) or {}
    return {
        "ok": bool(result.get("ok")),
        "status": result.get("status"),
        "vm_state": result.get("vm_state"),
        "refreshed": result.get("refreshed"),
        "relogged": result.get("relogged"),
        "checkpoint_required": bool(result.get("checkpoint_required")),
        "error": result.get("error") or result.get("message") or "",
        "expires_at": row.get("expires_at"),
    }


def expiring_ids(
    within_sec: int = 12 * 3600, relogin_cooldown_sec: int | None = None
) -> list[str]:
    """返回需要保活或自动重登的启用账号 ID。

    1. 正常/未检测账号（ok != False）：expires_at 距今 <= within_sec，或超过 within_sec 未保活。
    2. 失效账号（ok == False）：若具备重登凭据（密码或邮箱物料），且距离上次 checked_at 超过冷却时间，
       也纳入自动重登恢复队列。
    """
    now = int(time.time())
    if relogin_cooldown_sec is None:
        try:
            relogin_cooldown_sec = int(
                getattr(get_settings(), "proxy_relogin_retry_cooldown_sec", 6 * 3600) or 6 * 3600
            )
        except Exception:
            relogin_cooldown_sec = 6 * 3600
    out: list[str] = []
    for r in pool_store.list_public(status="all"):
        if not r.get("enabled"):
            continue
        aid = str(r["id"])
        if r.get("ok") is False:
            err_l = str(r.get("last_error") or "").lower()
            if r.get("checkpoint_required") or "checkpoint" in err_l:
                continue
            if not r.get("can_relogin"):
                continue
            checked_ts = _parse_ts(r.get("checked_at"))
            if checked_ts is None or (now - checked_ts) >= relogin_cooldown_sec:
                out.append(aid)
            continue

        exp = r.get("expires_at")
        if exp:
            try:
                if int(exp) - now <= within_sec:
                    out.append(aid)
                    continue
            except (TypeError, ValueError):
                pass
        lk_ts = _parse_ts(r.get("last_keepalive") or r.get("last_keepalive_at"))
        if lk_ts is None or (now - lk_ts) > within_sec:
            out.append(aid)
    return out


async def _run_scheduled_once() -> dict[str, Any] | None:
    settings = get_settings()
    if not settings.proxy_scheduled_keepalive:
        return None
    cooldown = int(getattr(settings, "proxy_relogin_retry_cooldown_sec", 6 * 3600) or 6 * 3600)
    ids = expiring_ids(12 * 3600, relogin_cooldown_sec=cooldown)
    if not ids:
        return None
    _log.info("scheduled keepalive/relogin triggered for %d account(s)", len(ids))
    return await start_job("keepalive", account_ids=ids)


async def scheduled_loop() -> None:
    """定时保活循环：启动后短暂延迟先检查一次，之后按间隔检查续期/自动重登。"""
    await asyncio.sleep(25)
    while True:
        try:
            await _run_scheduled_once()
        except RuntimeError:
            pass
        except Exception:  # noqa: BLE001
            _log.exception("scheduled keepalive tick failed")
        try:
            interval = max(
                60, int(getattr(get_settings(), "proxy_keepalive_interval_sec", 600) or 600)
            )
        except Exception:
            interval = 600
        await asyncio.sleep(interval)


_assign_task: asyncio.Task | None = None
_assign_loop: asyncio.Task | None = None
_prewarm_loop: asyncio.Task | None = None
_assign_lock = asyncio.Lock()
_log = logging.getLogger("muse-proxy.keepalive")


async def _prewarm_forever() -> None:
    """Keep protocol Noise WebSocket connections pre-warmed for instant streaming."""
    import sys

    if "unittest" in sys.modules:
        return
    await asyncio.sleep(2.0)
    while True:
        try:
            await asyncio.to_thread(engine.prewarm_protocol_pool)
        except Exception:  # noqa: BLE001
            _log.debug("protocol prewarm tick failed", exc_info=True)
        await asyncio.sleep(45.0)


async def assign_pending_once(cooldown_sec: int = 90) -> int:
    """给「已注册待分配」的号自动租工作区。失败的过冷却后再试。"""
    async with _assign_lock:
        ids = pool_store.pending_assign_ids(cooldown_sec=cooldown_sec)
        done = 0
        for aid in ids:
            try:
                result = await asyncio.to_thread(engine.test_account_session, aid)
                done += 1
                if result.get("assigned"):
                    _log.info("auto lease %s -> assigned", aid)
                else:
                    _log.info(
                        "auto lease %s still pending: %s",
                        aid,
                        result.get("message") or result.get("error") or "",
                    )
            except Exception:  # noqa: BLE001
                _log.exception("auto lease %s failed", aid)
            await asyncio.sleep(0.4)
        return done


def kick_assign() -> None:
    """入池时立刻补一次分配，不必干等轮询。"""
    global _assign_task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _assign_task is not None and not _assign_task.done():
        return
    _assign_task = loop.create_task(assign_pending_once())


async def _assign_forever() -> None:
    await asyncio.sleep(2)
    first = True
    while True:
        try:
            await assign_pending_once(0 if first else 90)
            first = False
        except Exception:  # noqa: BLE001
            _log.exception("assign loop failed")
        await asyncio.sleep(25)


def ensure_scheduler() -> None:
    global _sched, _assign_loop, _prewarm_loop
    if _sched is None or _sched.done():
        _sched = asyncio.create_task(scheduled_loop())
    if _assign_loop is None or _assign_loop.done():
        _assign_loop = asyncio.create_task(_assign_forever())
    if _prewarm_loop is None or _prewarm_loop.done():
        _prewarm_loop = asyncio.create_task(_prewarm_forever())

def latest_job() -> dict[str, Any] | None:
    """Most recent keepalive job row (UI progress helper)."""
    from app.db import get_db

    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM keepalive_jobs ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
    return dict(row) if row else None
