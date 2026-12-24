"""Local SQLite account pool — Cookie ciphertext is the authority (plan §12 P1)."""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from typing import Any

from app.db import get_db
from app.signup.crypto import decrypt_dict, encrypt_dict

ESSENTIAL_COOKIES = ("hatch_sess",)
VML_TTL = 2 * 86400  # muse.ai hatch_vml typical life (~48h); NEVER invent local +48h
_LOCK = threading.RLock()


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _now_ts() -> int:
    return int(time.time())


def _is_pos(v: Any) -> bool:
    try:
        return int(v) > 0
    except (TypeError, ValueError):
        return False


def parse_cookie_header(header: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in (header or "").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k, v = k.strip(), v.strip()
        if k:
            out[k] = v
    return out


def cookie_header_from_dict(cookies: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in (cookies or {}).items() if v)


def parse_set_cookie_headers(
    raw_headers: Any, *, now_ts: float | None = None
) -> tuple[dict[str, str], set[str], dict[str, int]]:
    """Parse Set-Cookie headers in order -> (updates, deleted_names, expires_unix).

    Handles Max-Age=0 / past Expires deletions followed by new Set-Cookie values
    (e.g. Muse clearing host-only hatch_vml before writing Domain=.muse.ai).
    """
    import datetime as _dt
    import email.utils as _eu
    import re as _re

    now = float(now_ts if now_ts is not None else time.time())
    updates: dict[str, str] = {}
    deleted: set[str] = set()
    exps: dict[str, int] = {}

    for raw in raw_headers or ():
        text = str(raw or "")
        parts = text.split(";")
        first = parts[0]
        if "=" not in first:
            continue
        name, val = first.split("=", 1)
        name = name.strip()
        val = val.strip()
        if not name:
            continue
        attrs = ";".join(parts[1:])
        max_age_m = _re.search(r"(?:^|;)\s*max-age\s*=\s*(-?\d+)", attrs, _re.I)
        exp_m = _re.search(r"(?:^|;)\s*expires\s*=\s*([^;]+)", attrs, _re.I)

        is_del = False
        exp_val: int | None = None
        if max_age_m:
            age = int(max_age_m.group(1))
            if age <= 0:
                is_del = True
            else:
                exp_val = int(now) + age
        elif exp_m:
            try:
                dt = _eu.parsedate_to_datetime(exp_m.group(1).strip())
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=_dt.timezone.utc)
                ts = int(dt.timestamp())
                if ts <= int(now):
                    is_del = True
                else:
                    exp_val = ts
            except Exception:
                pass

        if is_del or not val:
            updates.pop(name, None)
            exps.pop(name, None)
            deleted.add(name)
            continue

        deleted.discard(name)
        updates[name] = val
        if exp_val and exp_val > 0:
            exps[name] = exp_val

    return updates, deleted, exps


def account_expiry(cookies_exp: dict | None, base_ts: int | None = None) -> int | None:
    """Pick account expires_at from *real* Cookie expires only.

    Never invent base_ts+VML_TTL (+48h). Missing hatch_vml → best real cookie
    expiry, else None (UI shows expires_estimated).
    """
    ce = cookies_exp or {}
    vml = ce.get("hatch_vml")
    if _is_pos(vml):
        return int(vml)
    vals: list[int] = []
    for name in ("hatch_vml", "hatch_sess", "hatch_gw", *ESSENTIAL_COOKIES):
        if _is_pos(ce.get(name)):
            vals.append(int(ce[name]))
    if not vals:
        for v in ce.values():
            if _is_pos(v):
                vals.append(int(v))
    return min(vals) if vals else None


def _encrypt_cookies(cookies: dict[str, str], cookies_exp: dict | None = None) -> str:
    return encrypt_dict(
        {
            "cookies": cookies or {},
            "cookies_exp": cookies_exp or {},
            "cookie_header": cookie_header_from_dict(cookies or {}),
        }
    )


def _decrypt_row_secrets(row: dict[str, Any]) -> dict[str, Any]:
    blob = decrypt_dict(row.get("cookie_enc")) if row.get("cookie_enc") else {}
    cookies = blob.get("cookies") if isinstance(blob.get("cookies"), dict) else {}
    if not cookies and blob.get("cookie_header"):
        cookies = parse_cookie_header(str(blob.get("cookie_header") or ""))
    cookies_exp = blob.get("cookies_exp") if isinstance(blob.get("cookies_exp"), dict) else {}
    pwd_blob = decrypt_dict(row.get("password_enc")) if row.get("password_enc") else {}
    return {
        "cookies": cookies,
        "cookies_exp": cookies_exp,
        "cookie_header": blob.get("cookie_header") or cookie_header_from_dict(cookies),
        "password": (pwd_blob or {}).get("muse_login_password") or "",
    }


def _fp_obj(raw: str | None) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def _can_relogin_flags(row: dict[str, Any], secrets: dict[str, Any]) -> tuple[bool, bool]:
    """Return (has_password, can_relogin) without decrypting mail secrets."""
    has_pwd = bool(secrets.get("password"))
    email = str(row.get("email") or "").strip()
    if not email and row.get("label") and "@" in str(row.get("label")):
        email = str(row.get("label")).strip()
    if has_pwd and email:
        return True, True
    sid = str(row.get("signup_item_id") or "").strip()
    mail_ready = False
    try:
        with get_db() as conn:
            if not has_pwd:
                meta = conn.execute(
                    "SELECT password_enc, signup_item_id FROM pool_account_meta WHERE upstream_id=?",
                    (row["id"],),
                ).fetchone()
                if meta:
                    if meta["password_enc"]:
                        has_pwd = True
                    if not sid and meta["signup_item_id"]:
                        sid = str(meta["signup_item_id"]).strip()
            if sid:
                srow = conn.execute(
                    "SELECT email, mail_ready FROM signup_items WHERE id=?", (sid,)
                ).fetchone()
                if srow:
                    if not email and srow["email"]:
                        email = str(srow["email"]).strip()
                    mail_ready = bool(srow["mail_ready"])
            if not mail_ready and email:
                srow = conn.execute(
                    "SELECT mail_ready FROM signup_items WHERE lower(email)=lower(?) AND mail_ready=1 LIMIT 1",
                    (email,),
                ).fetchone()
                if srow:
                    mail_ready = True
    except Exception:
        pass
    return has_pwd, bool(email and (has_pwd or mail_ready))


def is_quota_exhausted(quota_raw: Any) -> bool:
    """Return True when weekly quota is >= 100% used and no bonus/topup balance remains."""
    if not quota_raw:
        return False
    if isinstance(quota_raw, str):
        try:
            quota = json.loads(quota_raw)
        except json.JSONDecodeError:
            return False
    else:
        quota = quota_raw
    if not isinstance(quota, dict):
        return False
    if quota.get("exhausted") is True:
        return True

    weekly = quota.get("weekly_used_pct")
    if weekly is None:
        weekly = quota.get("weekly_pct")
    if not isinstance(weekly, (int, float)) or float(weekly) < 100.0:
        return False

    extra = quota.get("extra_used_pct")
    if extra is None:
        extra = quota.get("extra_pct")
    if isinstance(extra, (int, float)) and float(extra) < 100.0:
        return False

    bal = quota.get("topup_balance")
    if isinstance(bal, (int, float)) and float(bal) > 0:
        return False
    return True


def _row_to_public(row: dict[str, Any], *, include_secrets: bool = False) -> dict[str, Any]:
    secrets = _decrypt_row_secrets(row) if (include_secrets or True) else {}
    # always need cookie_count; decrypt briefly
    if not secrets:
        secrets = _decrypt_row_secrets(row)
    cookies = secrets.get("cookies") or {}
    enabled = bool(row.get("enabled", 1))
    ok = row.get("ok")
    if ok is not None:
        ok = bool(ok)
    quota = None
    if row.get("quota_cache"):
        try:
            quota = json.loads(row["quota_cache"])
        except json.JSONDecodeError:
            quota = None
    if not enabled:
        status = "disabled"
    elif ok is True and row.get("assigned") == 0:
        status = "pending_vm"
    elif ok is True and is_quota_exhausted(quota):
        status = "no_quota"
    elif ok is True:
        status = "ok"
    elif ok is False:
        status = "invalid"
    else:
        status = "unknown"
    proxy = None
    if row.get("proxy_json"):
        try:
            proxy = json.loads(row["proxy_json"])
        except json.JSONDecodeError:
            proxy = None
    fp = _fp_obj(row.get("fingerprint_json"))
    email = row.get("email") or ""
    name = row.get("name") or ""
    label = row.get("label") or name or email or row.get("id") or ""
    account = email or label
    has_pwd, can_relogin = _can_relogin_flags(row, secrets)
    now_ts = time.time()
    q_dict = quota if isinstance(quota, dict) else {}
    vc_until_raw = q_dict.get("video_cooldown_until")
    try:
        vc_until = int(float(vc_until_raw)) if vc_until_raw else None
    except (TypeError, ValueError):
        vc_until = None
    v_cooling = bool(vc_until and vc_until > now_ts)
    v_ts_24h = _prune_video_ts(q_dict, now=now_ts)
    out: dict[str, Any] = {
        "id": row["id"],
        "label": label,
        "tag": label if label != account else (name or label),
        "name": name or label,
        "account": account,
        "email": email,
        "enabled": enabled,
        "ok": ok,
        "assigned": None if row.get("assigned") is None else bool(row.get("assigned")),
        "status": status,
        "note": row.get("note") or "",
        "remark": row.get("note") or "",
        "cookie_count": len(cookies),
        "has_cookie": bool(cookies),
        "hasCookie": bool(cookies),
        "has_password": has_pwd,
        "can_relogin": can_relogin,
        "essential_ok": all(cookies.get(n) for n in ESSENTIAL_COOKIES),
        "last_error": row.get("last_error") or "",
        "checkpoint_required": "checkpoint" in str(row.get("last_error") or "").lower(),
        "expires_at": row.get("expires_at"),
        "expires_estimated": not _is_pos((secrets.get("cookies_exp") or {}).get("hatch_vml")),
        "created_at": row.get("created_at"),
        "last_used": row.get("last_used_at"),
        "last_used_at": row.get("last_used_at"),
        "last_keepalive": row.get("last_keepalive_at"),
        "last_keepalive_at": row.get("last_keepalive_at"),
        "checked_at": row.get("checked_at"),
        "use_count": int(row.get("use_count") or 0),
        "quota": quota,
        "video_cooling": v_cooling,
        "video_cooldown_until": vc_until if v_cooling else None,
        "video_cooldown_reason": str(q_dict.get("video_cooldown_reason") or "") if v_cooling else "",
        "video_cooldown_mode": str(q_dict.get("video_cooldown_mode") or "") if v_cooling else "",
        "video_count_24h": len(v_ts_24h),
        "proxy": (
            {
                "server": (proxy or {}).get("server"),
                "username": (proxy or {}).get("username") or "",
                "has_password": bool((proxy or {}).get("password")),
            }
            if proxy
            else None
        ),
        "fingerprint": fp,
        "fingerprint_json": row.get("fingerprint_json"),
        "fingerprint_readonly": True,
        "signup_item_id": row.get("signup_item_id"),
    }
    if include_secrets:
        out["password"] = secrets.get("password") or ""
        out["cookie"] = ""  # never echo by default; use get_cookies()
        out["cookies"] = cookies
        out["cookies_exp"] = secrets.get("cookies_exp") or {}
        out["cookie_header"] = secrets.get("cookie_header") or ""
        if isinstance(fp, dict):
            out["fingerprint_text"] = json.dumps(fp, ensure_ascii=False, indent=2)
        elif fp:
            out["fingerprint_text"] = str(fp)
        else:
            out["fingerprint_text"] = ""
    return out


def list_raw() -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM pool_accounts ORDER BY created_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def list_public(*, status: str = "all", q: str = "") -> list[dict[str, Any]]:
    items = [_row_to_public(r) for r in list_raw()]
    st = (status or "all").lower()
    if st and st != "all":
        items = [a for a in items if a.get("status") == st]
    qq = (q or "").strip().lower()
    if qq:
        items = [
            a
            for a in items
            if qq in str(a.get("id") or "").lower()
            or qq in str(a.get("label") or "").lower()
            or qq in str(a.get("note") or "").lower()
            or qq in str(a.get("email") or "").lower()
            or qq in str(a.get("account") or "").lower()
            or qq in str(a.get("name") or "").lower()
        ]
    return items


def pending_assign_ids(*, cooldown_sec: int = 90) -> list[str]:
    """未检测，以及已注册但工作区还没租到的号。刚失败过的先冷却。"""
    import datetime as _dt

    now = time.time()
    out: list[str] = []
    for row in list_raw():
        if not row.get("enabled", 1):
            continue
        if "checkpoint" in str(row.get("last_error") or "").lower():
            continue
        ok = row.get("ok")
        assigned = row.get("assigned")
        unchecked = ok is None
        waiting_vm = ok in (1, True) and assigned in (0, False)
        if not unchecked and not waiting_vm:
            continue
        checked = str(row.get("checked_at") or "")
        if checked and cooldown_sec > 0:
            try:
                raw = checked[:19].replace("T", " ")
                ts = _dt.datetime.strptime(raw, "%Y-%m-%d %H:%M:%S").replace(
                    tzinfo=_dt.timezone.utc
                ).timestamp()
                if now - ts < cooldown_sec:
                    continue
            except (TypeError, ValueError):
                pass
        out.append(str(row["id"]))
    return out


def stats() -> dict[str, Any]:
    now = _now_ts()
    raw_rows = list_raw()
    items = [_row_to_public(r) for r in raw_rows]
    return {
        "total": len(items),
        "enabled": sum(1 for a in items if a.get("enabled")),
        "ok": sum(1 for a in items if a.get("status") == "ok"),
        "pending_vm": sum(1 for a in items if a.get("status") == "pending_vm"),
        "no_quota": sum(1 for a in items if a.get("status") == "no_quota"),
        "cooling": sum(
            1
            for r in raw_rows
            if r.get("enabled", 1)
            and r.get("cooldown_until")
            and int(r.get("cooldown_until") or 0) > now
        ),
        "invalid": sum(1 for a in items if a.get("status") == "invalid"),
        "disabled": sum(1 for a in items if a.get("status") == "disabled"),
        "with_cookie": sum(1 for a in items if a.get("has_cookie")),
    }


def get(aid: str) -> dict[str, Any] | None:
    if not aid:
        return None
    with get_db() as conn:
        row = conn.execute("SELECT * FROM pool_accounts WHERE id=?", (aid,)).fetchone()
    return dict(row) if row else None


def get_public(aid: str, *, include_secrets: bool = False) -> dict[str, Any] | None:
    row = get(aid)
    if not row:
        return None
    return _row_to_public(row, include_secrets=include_secrets)


def _resolve_signup_row(
    aid: str, row: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    row = row if row is not None else get(aid)
    if not row:
        return None
    sid = str(row.get("signup_item_id") or "").strip()
    email = str(row.get("email") or "").strip()
    with get_db() as conn:
        if not sid:
            meta = conn.execute(
                "SELECT signup_item_id, email FROM pool_account_meta WHERE upstream_id=?",
                (aid,),
            ).fetchone()
            if meta:
                sid = str(meta["signup_item_id"] or "").strip()
                if not email:
                    email = str(meta["email"] or "").strip()
        if sid:
            srow = conn.execute(
                "SELECT * FROM signup_items WHERE id=?", (sid,)
            ).fetchone()
            if srow:
                return dict(srow)
        srow = conn.execute(
            "SELECT * FROM signup_items WHERE upstream_account_id=? ORDER BY updated_at DESC LIMIT 1",
            (aid,),
        ).fetchone()
        if srow:
            return dict(srow)
        if email:
            srow = conn.execute(
                "SELECT * FROM signup_items WHERE lower(email)=lower(?) ORDER BY mail_ready DESC, updated_at DESC LIMIT 1",
                (email,),
            ).fetchone()
            if srow:
                return dict(srow)
    return None


def get_password(aid: str) -> str:
    row = get(aid)
    if not row:
        return ""
    pwd = str(_decrypt_row_secrets(row).get("password") or "")
    if pwd:
        return pwd
    with get_db() as conn:
        meta = conn.execute(
            "SELECT password_enc FROM pool_account_meta WHERE upstream_id=?", (aid,)
        ).fetchone()
    if meta and meta["password_enc"]:
        pwd = str((decrypt_dict(meta["password_enc"]) or {}).get("muse_login_password") or "")
        if pwd:
            return pwd
    srow = _resolve_signup_row(aid, row)
    if srow and srow.get("secret_enc"):
        pwd = str((decrypt_dict(srow["secret_enc"]) or {}).get("muse_login_password") or "")
        if pwd:
            return pwd
    return ""


def get_login_material(aid: str) -> dict[str, Any]:
    """Resolve email, password, linked signup_item_id, mail_secret, fingerprint, proxy."""
    row = get(aid) or {}
    email = str(row.get("email") or "").strip()
    pwd = get_password(aid)
    fp = _fp_obj(row.get("fingerprint_json"))
    with get_db() as conn:
        meta = conn.execute(
            "SELECT * FROM pool_account_meta WHERE upstream_id=?", (aid,)
        ).fetchone()
    if meta:
        if not email:
            email = str(meta["email"] or "").strip()
        if fp is None and meta["fingerprint_json"]:
            fp = _fp_obj(meta["fingerprint_json"])
    srow = _resolve_signup_row(aid, row) if row else None
    signup_item_id = None
    mail_secret: dict[str, Any] = {}
    mail_ready = False
    region = "US"
    if srow:
        signup_item_id = str(srow.get("id") or "") or None
        if not email:
            email = str(srow.get("email") or "").strip()
        region = str(srow.get("region") or "US")
        mail_secret = decrypt_dict(srow.get("secret_enc")) or {}
        if not pwd:
            pwd = str(mail_secret.get("muse_login_password") or "")
        mail_ready = bool(
            email
            and (
                (mail_secret.get("client_id") and mail_secret.get("refresh_token"))
                or mail_secret.get("password")
            )
        )
        if fp is None and srow.get("csrf_meta_enc"):
            smeta = decrypt_dict(srow.get("csrf_meta_enc")) or {}
            if isinstance(smeta.get("fingerprint"), dict):
                fp = smeta["fingerprint"]
    if not email and row.get("label") and "@" in str(row.get("label")):
        email = str(row["label"]).strip()
    return {
        "account_id": aid,
        "email": email,
        "password": pwd,
        "signup_item_id": signup_item_id,
        "mail_secret": mail_secret,
        "mail_ready": mail_ready,
        "can_relogin": bool(email and (pwd or mail_ready)),
        "fingerprint": fp if isinstance(fp, dict) else None,
        "proxy": get_proxy(aid),
        "region": region,
    }


def get_proxy(aid: str) -> dict | None:
    row = get(aid) or {}
    raw = row.get("proxy_json")
    if not raw:
        return None
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else None
    except Exception:
        return None


def get_cookies(aid: str) -> tuple[dict[str, str], dict[str, Any]]:
    row = get(aid)
    if not row:
        return {}, {}
    secrets = _decrypt_row_secrets(row)
    return secrets.get("cookies") or {}, secrets.get("cookies_exp") or {}


def add_account(
    *,
    cookies: dict[str, str] | None = None,
    cookie_header: str = "",
    label: str = "",
    email: str = "",
    name: str = "",
    note: str = "",
    password: str | None = None,
    fingerprint: Any = None,
    signup_item_id: str | None = None,
    proxy: dict[str, Any] | None = None,
    cookies_exp: dict | None = None,
    enabled: bool = True,
    assigned: bool | None = None,
) -> dict[str, Any]:
    cookies = dict(cookies or {})
    if cookie_header and not cookies:
        cookies = parse_cookie_header(cookie_header)
    if not any(cookies.get(n) for n in ESSENTIAL_COOKIES):
        raise ValueError("missing_essential_cookie:hatch_sess")
    aid = uuid.uuid4().hex[:12]
    now = _now_iso()
    ts = _now_ts()
    exp = {k: int(v) for k, v in (cookies_exp or {}).items() if _is_pos(v)}
    expires_at = account_expiry(exp, ts)
    if expires_at is None and cookies.get("hatch_sess"):
        # 服务端没回 Set-Cookie 时，按 hatch_sess 的公开 Max-Age(30 天) 估算
        expires_at = ts + 30 * 86400
    email_v = (email or "").strip()
    label_v = (label or email_v or name or aid).strip()
    name_v = (name or "").strip()
    fp_json = None
    if fingerprint is not None:
        fp_json = (
            fingerprint
            if isinstance(fingerprint, str)
            else json.dumps(fingerprint, ensure_ascii=False)
        )
    pwd_enc = (
        encrypt_dict({"muse_login_password": password}) if password else None
    )
    cookie_enc = _encrypt_cookies(cookies, exp)
    proxy_json = json.dumps(proxy, ensure_ascii=False) if proxy else None
    with _LOCK:
        with get_db() as conn:
            conn.execute(
                """INSERT INTO pool_accounts(
                    id, label, email, name, password_enc, cookie_enc,
                    fingerprint_json, proxy_json, status, enabled, ok,
                    quota_cache, expires_at, use_count, note, signup_item_id,
                    created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    aid,
                    label_v,
                    email_v,
                    name_v,
                    pwd_enc,
                    cookie_enc,
                    fp_json,
                    proxy_json,
                    "unknown",
                    1 if enabled else 0,
                    None,
                    None,
                    expires_at,
                    0,
                    note or "",
                    signup_item_id,
                    now,
                    now,
                ),
            )
            # keep legacy meta in sync for older readers
            conn.execute(
                """INSERT INTO pool_account_meta(
                    upstream_id, email, name, password_enc, fingerprint_json,
                    signup_item_id, updated_at
                ) VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(upstream_id) DO UPDATE SET
                    email=excluded.email,
                    name=excluded.name,
                    password_enc=COALESCE(excluded.password_enc, pool_account_meta.password_enc),
                    fingerprint_json=COALESCE(excluded.fingerprint_json, pool_account_meta.fingerprint_json),
                    signup_item_id=COALESCE(excluded.signup_item_id, pool_account_meta.signup_item_id),
                    updated_at=excluded.updated_at
                """,
                (aid, email_v, name_v, pwd_enc, fp_json, signup_item_id, now),
            )
    if assigned is not None:
        update(aid, ok=True, assigned=assigned)
    return get_public(aid) or {"id": aid}


def import_batch(pairs: list[tuple[str, str]], *, replace: bool = False) -> dict[str, Any]:
    """pairs: (label, cookie_header)."""
    added: list[dict[str, Any]] = []
    essential_missing = 0
    with _LOCK:
        if replace:
            for row in list_raw():
                delete(row["id"])
        for label, header in pairs:
            try:
                acc = add_account(
                    cookie_header=header,
                    label=label,
                    email=label if "@" in label else "",
                    note="导入 Cookie",
                )
                added.append(acc)
            except ValueError:
                essential_missing += 1
    return {
        "added": added,
        "count": len(added),
        "essential_missing": essential_missing,
        "warning": (
            f"{essential_missing} 行缺少 hatch_sess" if essential_missing else ""
        ),
    }


def update(
    aid: str,
    *,
    label: str | None = None,
    email: str | None = None,
    name: str | None = None,
    note: str | None = None,
    enabled: bool | None = None,
    password: str | None = None,
    cookie_header: str | None = None,
    cookies: dict[str, str] | None = None,
    cookies_exp: dict | None = None,
    proxy: dict[str, Any] | None = None,
    ok: bool | None = None,
    assigned: bool | None = None,
    quota: Any = None,
    touch_used: bool = False,
    touch_keepalive: bool = False,
    bump_use: bool = False,
    checked: bool = False,
    expires_at: int | None = None,
    last_error: str | None = None,
) -> dict[str, Any] | None:
    row = get(aid)
    if not row:
        return None
    now = _now_iso()
    fields: dict[str, Any] = {"updated_at": now}
    if label is not None:
        fields["label"] = label
    if email is not None:
        fields["email"] = email
    if name is not None:
        fields["name"] = name
    if note is not None:
        fields["note"] = note
    if enabled is not None:
        fields["enabled"] = 1 if enabled else 0
    if assigned is not None:
        fields["assigned"] = 1 if assigned else 0
    if ok is not None:
        fields["ok"] = 1 if ok else 0
        assigned_flag = fields.get("assigned", row.get("assigned"))
        cur_quota = quota if quota is not None else row.get("quota_cache")
        if not ok:
            fields["status"] = "invalid"
        elif assigned_flag == 0:
            fields["status"] = "pending_vm"
        elif is_quota_exhausted(cur_quota):
            fields["status"] = "no_quota"
        else:
            fields["status"] = "ok"
        if ok and last_error is None:
            fields["last_error"] = None
    if last_error is not None:
        fields["last_error"] = last_error or None
    if quota is not None:
        fields["quota_cache"] = json.dumps(quota, ensure_ascii=False)
        if "status" not in fields and row.get("ok") in (1, True) and row.get("assigned") != 0:
            fields["status"] = "no_quota" if is_quota_exhausted(quota) else "ok"
    if proxy is not None:
        fields["proxy_json"] = json.dumps(proxy, ensure_ascii=False)
    if password is not None:
        fields["password_enc"] = (
            encrypt_dict({"muse_login_password": password}) if password else None
        )
    if cookie_header is not None or cookies is not None:
        cur_cookies, cur_exp = get_cookies(aid)
        new_cookies = dict(cookies) if cookies is not None else cur_cookies
        if cookie_header is not None:
            new_cookies = parse_cookie_header(cookie_header)
        if cookies_exp is not None:
            new_exp = {k: int(v) for k, v in cookies_exp.items() if _is_pos(v)}
        elif cookie_header is not None:
            new_exp = {}
        else:
            new_exp = {
                k: int(v)
                for k, v in cur_exp.items()
                if _is_pos(v) and k in new_cookies and new_cookies[k] == cur_cookies.get(k)
            }
        if not any(new_cookies.get(n) for n in ESSENTIAL_COOKIES):
            raise ValueError("missing_essential_cookie:hatch_sess")
        fields["cookie_enc"] = _encrypt_cookies(new_cookies, new_exp)
        fields["expires_at"] = account_expiry(new_exp)  # real Cookie expires only
    if expires_at is not None:
        fields["expires_at"] = expires_at
    if assigned is not None:
        fields["assigned"] = 1 if assigned else 0
    if touch_used:
        fields["last_used_at"] = now
    if touch_keepalive:
        fields["last_keepalive_at"] = now
    if checked:
        fields["checked_at"] = now
    if bump_use:
        fields["use_count"] = int(row.get("use_count") or 0) + 1

    cols = ", ".join(f"{k}=?" for k in fields)
    vals = list(fields.values()) + [aid]
    with _LOCK:
        with get_db() as conn:
            conn.execute(f"UPDATE pool_accounts SET {cols} WHERE id=?", vals)
            # sync meta subset
            meta_email = fields.get("email", row.get("email"))
            meta_name = fields.get("name", row.get("name"))
            meta_pwd = fields.get("password_enc", row.get("password_enc"))
            conn.execute(
                """INSERT INTO pool_account_meta(
                    upstream_id, email, name, password_enc, fingerprint_json,
                    signup_item_id, updated_at
                ) VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(upstream_id) DO UPDATE SET
                    email=excluded.email,
                    name=excluded.name,
                    password_enc=COALESCE(excluded.password_enc, pool_account_meta.password_enc),
                    updated_at=excluded.updated_at
                """,
                (
                    aid,
                    meta_email,
                    meta_name,
                    meta_pwd,
                    row.get("fingerprint_json"),
                    row.get("signup_item_id"),
                    now,
                ),
            )
    return get_public(aid)


def delete(aid: str) -> bool:
    with _LOCK:
        with get_db() as conn:
            cur = conn.execute("DELETE FROM pool_accounts WHERE id=?", (aid,))
            conn.execute("DELETE FROM pool_account_meta WHERE upstream_id=?", (aid,))
            return cur.rowcount > 0




def _today() -> str:
    import datetime as _dt

    return _dt.datetime.now().strftime("%Y-%m-%d")


def global_daily_used() -> int:
    day = _today()
    with get_db() as conn:
        rows = conn.execute(
            "SELECT daily_used, daily_reset_on FROM pool_accounts"
        ).fetchall()
    return sum(int(r["daily_used"] or 0) for r in rows if (r["daily_reset_on"] or "") == day)


def note_use(aid: str) -> None:
    day = _today()
    with get_db() as conn:
        row = conn.execute(
            "SELECT daily_used, daily_reset_on FROM pool_accounts WHERE id=?", (aid,)
        ).fetchone()
        if not row:
            return
        used = int(row["daily_used"] or 0)
        if (row["daily_reset_on"] or "") != day:
            used = 0
        conn.execute(
            "UPDATE pool_accounts SET use_count=use_count+1, daily_used=?, daily_reset_on=?, "
            "last_used_at=?, updated_at=? WHERE id=?",
            (used + 1, day, _now_iso(), _now_iso(), aid),
        )


def note_cooldown(aid: str, minutes: int, *, streak: bool = False,
                  disable_at: int = 0, cap_min: int = 0) -> str:
    """408/403 后冷却；连续次数达到阈值直接停用。返回 new state。"""
    minutes = max(0, int(minutes))
    if cap_min:
        minutes = min(minutes, int(cap_min))
    until = _now_ts() + minutes * 60
    with get_db() as conn:
        row = conn.execute(
            "SELECT e408_streak, enabled FROM pool_accounts WHERE id=?", (aid,)
        ).fetchone()
        if not row:
            return "missing"
        streak_val = int(row["e408_streak"] or 0) + (1 if streak else 0)
        disable = bool(disable_at and streak_val >= disable_at)
        conn.execute(
            "UPDATE pool_accounts SET cooldown_until=?, e408_streak=?, enabled=?, updated_at=? WHERE id=?",
            (until, streak_val, 0 if disable else int(row["enabled"] or 0), _now_iso(), aid),
        )
        return "disabled" if disable else "cooldown"


def reset_408(aid: str) -> None:
    with get_db() as conn:
        conn.execute(
            "UPDATE pool_accounts SET e408_streak=0, cooldown_until=NULL WHERE id=?", (aid,)
        )


def mark_quota_exhausted(aid: str, reason: str = "") -> dict[str, Any] | None:
    """Mark an account's cached quota as exhausted and reflect status='no_quota'."""
    if not aid:
        return None
    row = get(aid)
    if not row:
        return None
    cur: dict[str, Any] = {}
    if row.get("quota_cache"):
        try:
            parsed = json.loads(row["quota_cache"])
            if isinstance(parsed, dict):
                cur = parsed
        except json.JSONDecodeError:
            cur = {}
    cur["found"] = True
    cur["exhausted"] = True
    cur.setdefault("plan", cur.get("plan") or "Unknown")
    if cur.get("weekly_used_pct") is None:
        cur["weekly_used_pct"] = 100
    cur["weekly_pct"] = cur.get("weekly_used_pct")
    cur["checked_at"] = time.time()
    if reason:
        cur["exhausted_reason"] = str(reason)[:200]
    err_msg = str(reason or "额度已用尽")[:300]
    return update(aid, quota=cur, checked=True, last_error=err_msg)


VIDEO_WINDOW_SEC = 86400
VIDEO_QUOTA_MIN_COOLDOWN = 1800
VIDEO_QUOTA_MAX_COOLDOWN = 21600
VIDEO_WEEKLY_COOLDOWN_SEC = 21600
VIDEO_WEEKLY_COOLDOWN_MAX_SEC = 86400
VIDEO_QUOTA_BUFFER_SEC = 300
VIDEO_REGION_COOLDOWN_SEC = 21600

_MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}
_WEEKLY_RESET_DATE_RE = re.compile(
    r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?\b",
    re.I,
)


def _parse_quota_dict(quota_raw: Any) -> dict[str, Any]:
    if not quota_raw:
        return {}
    if isinstance(quota_raw, str):
        try:
            parsed = json.loads(quota_raw)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return dict(quota_raw) if isinstance(quota_raw, dict) else {}


def _prune_video_ts(quota_raw: Any, now: float | None = None) -> list[float]:
    """Return sorted video generation timestamps within the rolling 24h window."""
    q = _parse_quota_dict(quota_raw)
    raw = q.get("video_timestamps")
    if not isinstance(raw, list):
        return []
    cur = time.time() if now is None else float(now)
    cutoff = cur - VIDEO_WINDOW_SEC
    out: list[float] = []
    for item in raw:
        try:
            ts = float(item)
        except (TypeError, ValueError):
            continue
        if ts >= cutoff:
            out.append(ts)
    out.sort()
    return out


def _weekly_reset_ts(quota_raw: Any, now: float | None = None) -> float:
    """Parse weekly reset timestamp from resets_at or weekly_reset ('resets on Dec 25')."""
    import datetime as _dt

    q = _parse_quota_dict(quota_raw)
    cur = time.time() if now is None else float(now)
    ra = q.get("resets_at")
    if isinstance(ra, (int, float)) and ra > 0:
        ts = float(ra) / 1000.0 if float(ra) > 1e12 else float(ra)
        return ts if ts > cur else 0.0
    if isinstance(ra, str) and ra.strip():
        s = ra.strip()
        try:
            num = float(s)
            ts = num / 1000.0 if num > 1e12 else num
            return ts if ts > cur else 0.0
        except ValueError:
            pass
        try:
            dt = _dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_dt.timezone.utc)
            ts = dt.timestamp()
            return ts if ts > cur else 0.0
        except ValueError:
            pass

    wr = str(q.get("weekly_reset") or "").strip()
    if wr:
        m = _WEEKLY_RESET_DATE_RE.search(wr)
        if m:
            month = _MONTH_MAP.get(m.group(1).lower())
            day = int(m.group(2))
            now_dt = _dt.datetime.fromtimestamp(cur, tz=_dt.timezone.utc)
            year = int(m.group(3)) if m.group(3) else now_dt.year
            if month:
                try:
                    cand = _dt.datetime(year, month, day, 0, 0, 0, tzinfo=_dt.timezone.utc)
                    if not m.group(3) and cand.timestamp() <= cur - 86400:
                        cand = _dt.datetime(year + 1, month, day, 0, 0, 0, tzinfo=_dt.timezone.utc)
                    if cand.timestamp() > cur:
                        return cand.timestamp()
                except ValueError:
                    pass
    return 0.0


def is_video_cooling(quota_raw: Any, now: float | None = None) -> bool:
    """Return True when an account is in rolling video-quota cooldown (chat/image still usable)."""
    q = _parse_quota_dict(quota_raw)
    until = q.get("video_cooldown_until")
    if not until:
        return False
    try:
        return float(until) > (time.time() if now is None else now)
    except (TypeError, ValueError):
        return False


def record_video_success(aid: str) -> None:
    """Record a completed video timestamp (rolling 24h) and reset video quota cooldown/streak."""
    if not aid:
        return
    row = get(aid)
    if not row:
        return
    now = time.time()
    cur = _parse_quota_dict(row.get("quota_cache"))
    vts = _prune_video_ts(cur, now=now)
    vts.append(now)
    cur["video_timestamps"] = vts
    cur.pop("video_cooldown_until", None)
    cur.pop("video_cooldown_reason", None)
    cur.pop("video_cooldown_mode", None)
    cur.pop("video_quota_streak", None)
    update(aid, quota=cur)


def mark_video_cooldown(
    aid: str,
    reason: str = "",
    minutes: int | None = None,
    *,
    mode: str = "quota",
) -> int:
    """Put only the video channel into graduated cooldown inside quota_cache JSON."""
    if not aid:
        return 0
    row = get(aid)
    if not row:
        return 0
    now = time.time()
    cur = _parse_quota_dict(row.get("quota_cache"))
    eff_mode = (mode or "quota").strip().lower()
    if eff_mode == "quota" and reason:
        try:
            from app.muse_engine.quota_http import is_weekly_video_quota_text

            if is_weekly_video_quota_text(reason):
                eff_mode = "weekly"
        except Exception:
            pass

    if minutes is not None:
        until = int(now) + max(1, int(minutes)) * 60
    elif eff_mode == "region":
        until = int(now) + VIDEO_REGION_COOLDOWN_SEC
    elif eff_mode == "weekly":
        streak = int(cur.get("video_quota_streak") or 0) + 1
        cur["video_quota_streak"] = streak
        reset_ts = _weekly_reset_ts(cur, now=now)
        if reset_ts > now:
            until = int(
                max(
                    now + VIDEO_QUOTA_MIN_COOLDOWN,
                    min(reset_ts + VIDEO_QUOTA_BUFFER_SEC, now + VIDEO_WEEKLY_COOLDOWN_MAX_SEC),
                )
            )
        else:
            until = int(now) + VIDEO_WEEKLY_COOLDOWN_SEC
    else:
        streak = int(cur.get("video_quota_streak") or 0) + 1
        cur["video_quota_streak"] = streak
        vts = _prune_video_ts(cur, now=now)
        cur["video_timestamps"] = vts
        esc = (3600, 7200, 14400, 21600)[min(streak - 1, 3)]
        if vts:
            rolling_wake = min(vts) + VIDEO_WINDOW_SEC + VIDEO_QUOTA_BUFFER_SEC
            target = max(rolling_wake, now + VIDEO_QUOTA_MIN_COOLDOWN)
            if streak > 1:
                target = max(target, now + esc)
            until = int(min(target, now + VIDEO_QUOTA_MAX_COOLDOWN))
        else:
            until = int(now) + esc

    cur["video_cooldown_until"] = until
    cur["video_cooldown_mode"] = eff_mode
    if reason:
        cur["video_cooldown_reason"] = str(reason)[:200]
    update(aid, quota=cur, last_error=str(reason or "视频额度冷却中")[:300])
    return until


def clear_video_cooldown(aid: str) -> None:
    if not aid:
        return
    row = get(aid)
    if not row:
        return
    cur = _parse_quota_dict(row.get("quota_cache"))
    removed = False
    for k in ("video_cooldown_until", "video_cooldown_reason", "video_cooldown_mode", "video_quota_streak"):
        if k in cur:
            cur.pop(k, None)
            removed = True
    if removed:
        update(aid, quota=cur, last_error="")


def clear_all_cooldowns(aid: str) -> None:
    """Clear both general 403/408 cooldown and video-only rolling cooldown."""
    if not aid:
        return
    reset_408(aid)
    clear_video_cooldown(aid)


def merge_quota_refresh(
    aid: str,
    new_quota: dict[str, Any],
    *,
    cookies: dict[str, str] | None = None,
    cookies_exp: dict | None = None,
) -> dict[str, Any]:
    """Save refreshed HTTP quota while preserving video cooldown unless weekly quota actually reset."""
    now = time.time()
    row = get(aid)
    old_q = _parse_quota_dict(row.get("quota_cache") if row else None)
    merged = dict(new_quota or {})

    vts = _prune_video_ts(old_q, now=now)
    if vts:
        merged["video_timestamps"] = vts

    old_reset = str(old_q.get("resets_at") or old_q.get("weekly_reset") or "").strip()
    new_reset = str(merged.get("resets_at") or merged.get("weekly_reset") or "").strip()
    old_pct = old_q.get("weekly_used_pct")
    if old_pct is None:
        old_pct = old_q.get("weekly_pct")
    new_pct = merged.get("weekly_used_pct")
    if new_pct is None:
        new_pct = merged.get("weekly_pct")

    quota_reset = False
    try:
        if new_pct is not None and float(new_pct) == 0.0:
            quota_reset = True
        elif old_reset and new_reset and old_reset != new_reset:
            quota_reset = True
        elif old_pct is not None and new_pct is not None and float(new_pct) + 10.0 < float(old_pct):
            quota_reset = True
    except (TypeError, ValueError):
        pass

    if not quota_reset and is_video_cooling(old_q, now=now):
        for k in ("video_cooldown_until", "video_cooldown_reason", "video_cooldown_mode", "video_quota_streak"):
            if k in old_q:
                merged[k] = old_q[k]

    update(
        aid,
        ok=True,
        checked=True,
        quota=merged,
        cookies=cookies,
        cookies_exp=cookies_exp,
        last_error="" if quota_reset else None,
    )
    return merged


def earliest_video_cooldown(
    exclude_ids: set[str] | None = None,
    *,
    only_if_all_cooling: bool = False,
) -> int | None:
    """Return earliest future video_cooldown_until across eligible accounts.

    When ``only_if_all_cooling=True``, returns ``None`` if at least one eligible account
    is NOT currently in video cooldown (preventing false 429s when other failures occurred).
    """
    now = time.time()
    blocked = set(exclude_ids or ())
    best: int | None = None
    saw_ready = False
    for r in list_raw():
        if r.get("id") in blocked:
            continue
        if not r.get("enabled", 1) or r.get("assigned") == 0:
            continue
        if is_quota_exhausted(r.get("quota_cache")):
            continue
        cd = r.get("cooldown_until")
        if cd and int(cd) > now:
            continue
        cookies, _ = get_cookies(r["id"])
        if not cookies:
            continue
        q = _parse_quota_dict(r.get("quota_cache"))
        until = q.get("video_cooldown_until")
        cooling_here = False
        if until:
            try:
                ts = int(float(until))
                if ts > now:
                    cooling_here = True
                    if best is None or ts < best:
                        best = ts
            except (TypeError, ValueError):
                pass
        if not cooling_here:
            saw_ready = True
    if only_if_all_cooling and saw_ready:
        return None
    return best


def pick_account(
    *,
    preferred_id: str | None = None,
    force_rotate: bool = False,
    exclude_ids: set[str] | None = None,
    min_interval_sec: int = 0,
    jitter_pct: int = 0,
    daily_quota: int = 0,
    channel: str = "",
) -> dict[str, Any] | None:
    """Affinity sticky ~15 uses then LRU among enabled+cookie accounts; fair round-robin for video.

    会跳过：冷却中 / 当日额度用尽 / 距上次使用不足最小间隔（含抖动）。
    """
    import datetime as _dt
    import random as _random

    now = _now_ts()
    day = _today()

    def _usable(r: dict[str, Any]) -> bool:
        if not r.get("enabled", 1):
            return False
        if r.get("assigned") == 0:
            return False
        if is_quota_exhausted(r.get("quota_cache")):
            return False
        if channel == "video" and is_video_cooling(r.get("quota_cache"), now=now):
            return False
        cd = r.get("cooldown_until")
        if cd and int(cd) > now:
            return False
        if daily_quota:
            used = int(r.get("daily_used") or 0)
            if (r.get("daily_reset_on") or "") != day:
                used = 0
            if used >= daily_quota:
                return False
        if min_interval_sec and r.get("last_used_at"):
            try:
                last = _dt.datetime.strptime(str(r["last_used_at"])[:19], "%Y-%m-%d %H:%M:%S")
                last_ts = last.replace(tzinfo=_dt.timezone.utc).timestamp()
                gap = int(min_interval_sec * (1 + _random.random() * max(0, jitter_pct) / 100))
                if now - last_ts < gap:
                    return False
            except Exception:
                pass
        return True

    with _LOCK:
        rows = [
            r
            for r in list_raw()
            if _usable(r)
        ]
        live = []
        for r in rows:
            cookies, _ = get_cookies(r["id"])
            if cookies:
                live.append(r)
        if not live:
            return None
        blocked = set(exclude_ids or [])
        available = [a for a in live if a["id"] not in blocked] or (
            [] if exclude_ids else live
        )
        if not available:
            return None
        live = available
        # Video requests rotate fairly across the pool instead of hammering one sticky account
        if preferred_id and not force_rotate and channel != "video":
            for a in live:
                if a["id"] == preferred_id and a.get("ok") is not False:
                    uses = int(a.get("use_count") or 0)
                    if uses % 15 != 0 or uses == 0:
                        update(a["id"], bump_use=True, touch_used=True)
                        return get_public(a["id"], include_secrets=True)
        # prefer ok is not False, then least recently used (and fewest 24h videos for video channel)
        def sort_key(a: dict[str, Any]):
            bad = 1 if a.get("ok") is False or a.get("ok") == 0 else 0
            last = a.get("last_used_at") or ""
            if channel == "video":
                v_cnt = len(_prune_video_ts(a.get("quota_cache"), now=now))
                return (bad, v_cnt, last, int(a.get("use_count") or 0))
            return (bad, last, int(a.get("use_count") or 0))

        live_sorted = sorted(live, key=sort_key)
        chosen = live_sorted[0]
        update(chosen["id"], bump_use=True, touch_used=True)
        return get_public(chosen["id"], include_secrets=True)


def apply_session_renewal(
    aid: str,
    cookies: dict[str, str],
    cookies_exp: dict | None = None,
    *,
    ok: bool = True,
    assigned: bool | None = None,
) -> None:
    update(
        aid,
        cookies=cookies,
        cookies_exp=cookies_exp,
        ok=ok,
        assigned=assigned,
        touch_keepalive=True,
        checked=True,
        expires_at=account_expiry(cookies_exp or {}),  # real Cookie expires only; None if unknown
    )
