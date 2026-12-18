#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
muse.ai checkpoint 自动验证执行器
=================================
输入：账号 cookie + checkpoint_url（或邮箱，从号池查）
输出：验证通过后的新 cookie，回写号池 status=ok

用法:
  python checkpoint_runner.py --aid <账号ID>
  python checkpoint_runner.py --email <邮箱>
  python checkpoint_runner.py --cookies "<cookie字符串>" --checkpoint-url "<url>"
  python checkpoint_runner.py --scan          # 扫描所有验证中的账号自动处理
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, "/root/domiex/muse2api")

from app.pool import store as pool_store
from app.signup.crypto import decrypt_dict, encrypt_dict

from app.checkpoint_solver import (
    solve_recaptcha, upload_face_photo, wait_checkpoint_done,
    collect_cookies, log,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

PROXY = "http://127.0.0.1:18081"  # 住宅代理 relay
USE_CLOAK = True  # CloakBrowser 是唯一能稳定过 reCAPTCHA 的引擎


def make_browser(pw=None):
    """优先 CloakBrowser（C++级反检测），失败回退普通 Chromium。"""
    if USE_CLOAK:
        try:
            import cloakbrowser
            ctx = cloakbrowser.launch_persistent_context(
                "/tmp/muse_cp_profile",
                headless=True,
                proxy=PROXY,
                geoip=True,
                humanize=True,
                human_preset="careful",
                args=["--fingerprint-allow-3p-cookies"],
            )
            log("使用 CloakBrowser Pro + 住宅代理")
            return ctx, None
        except Exception as e:
            log(f"CloakBrowser 启动失败，回退 Chromium: {str(e)[:80]}")
    # 回退：用传入的 pw（若没有则新建）
    if pw is None:
        from playwright.sync_api import sync_playwright
        pw = sync_playwright().start()
    browser = pw.chromium.launch(headless=True, args=[
        "--no-sandbox", "--disable-dev-shm-usage",
        "--disable-blink-features=AutomationControlled",
    ], proxy={"server": PROXY})
    ctx = browser.new_context(viewport=VIEWPORT, locale="zh-CN")
    return ctx, browser


MUSE_BASE = "https://muse.ai"
CHECKPOINT_HOST = "auth.meta.com"
VIEWPORT = {"width": 1280, "height": 900}


def get_account(aid: str = "", email: str = "") -> dict | None:
    rows = pool_store.list_raw()
    for r in rows:
        if aid and str(r.get("id")) == aid:
            return r
        if email and str(r.get("email", "")).lower() == email.lower():
            return r
    return None


def decrypt_cookie(account: dict) -> str:
    enc = account.get("cookie_enc")
    if not enc:
        return ""
    d = decrypt_dict(enc) or {}
    # 兼容多种存储格式
    for k in ("cookie_header", "cookie", "header", "cookies"):
        v = d.get(k)
        if v:
            if isinstance(v, dict):
                return "; ".join(f"{kk}={vv}" for kk, vv in v.items())
            return str(v)
    return ""


def get_checkpoint_url(account: dict) -> str:
    """从 last_error / note / message 中提取 checkpoint URL。"""
    import re
    blob = " ".join(str(account.get(k) or "") for k in ("last_error", "note", "message"))
    m = re.search(r"https://auth\.meta\.com/checkpoints/\d+/?[^\s\"']*", blob)
    if m:
        return m.group(0).rstrip(".,;)")
    return ""


def set_cookies_to_context(context, cookie_header: str, domain: str = ""):
    """把 cookie 字符串注入浏览器上下文（多域名，覆盖 muse + Meta）。"""
    # Meta 域名 cookie（datr/fs/locale 等）+ muse 域名 cookie 都要注入
    domains = [".muse.ai", ".meta.com", ".facebook.com", ".fbsbx.com",
               "auth.meta.com", "www.facebook.com"]
    cookies = []
    for part in cookie_header.split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name, value = name.strip(), value.strip()
        # 所有 cookie 注入所有相关域名（浏览器会按域名匹配使用）
        for d in domains:
            cookies.append({"name": name, "value": value, "domain": d, "path": "/"})
    if cookies:
        try:
            context.add_cookies(cookies)
        except Exception:
            # 某些域名 cookie 不被接受，逐个加
            for c in cookies:
                try:
                    context.add_cookies([c])
                except Exception:
                    pass
    return len(cookies)


def process_account(account: dict, headless: bool = True) -> dict:
    """处理单个验证中账号，返回结果字典。"""
    aid = account.get("id", "")
    email = account.get("email", "")
    result = {"id": aid, "email": email, "ok": False, "error": ""}

    cookie_header = decrypt_cookie(account)
    cp_url = get_checkpoint_url(account)
    if not cookie_header:
        result["error"] = "无 cookie"
        return result
    if not cp_url:
        result["error"] = "无 checkpoint_url（需先从 /api/auth/check 获取）"
        return result

    ctx, browser = make_browser(None)
    if ctx is None:
        result["error"] = "浏览器启动失败"
        return result

    def close_browser():
        try:
            if browser is not None:
                browser.close()
            else:
                ctx.close()
        except Exception:
            pass

    try:
        n = set_cookies_to_context(ctx, cookie_header)
        log(f"[{aid}] 注入 {n} 个 cookie")

        page = ctx.new_page()
        page.goto(cp_url, timeout=60000)
        page.wait_for_timeout(4000)
        log(f"[{aid}] 打开 checkpoint: {page.url[:80]}")

        # 解 reCAPTCHA
        if not solve_recaptcha(page, timeout=300):
            result["error"] = "reCAPTCHA 求解失败"
            close_browser()
            return result

        # 过脸上传
        if not upload_face_photo(page, timeout=60):
            log(f"[{aid}] 未找到上传入口（可能无需上传）")

        # 等待完成
        if not wait_checkpoint_done(page, timeout=180):
            result["error"] = "checkpoint 未完成"
            close_browser()
            return result

        # 收集新 cookie
        new_cookie = collect_cookies(ctx)
        if new_cookie:
            # 安全回写：只更新该账号，不删其他账号
            pool_store.update(
                aid, cookie_header=new_cookie, ok=True, enabled=True,
                last_error=None, note="checkpoint 自动验证通过",
            )
            result["ok"] = True
            result["cookie_len"] = len(new_cookie)
            log(f"[{aid}] ✅ 验证通过，cookie 已回写（安全单点更新）")
        else:
            result["error"] = "无新 cookie"

    except Exception as e:
        result["error"] = str(e)[:300]
        log(f"[{aid}] 异常: {str(e)[:150]}")
    finally:
        close_browser()

    return result


def scan_and_process(headless: bool = True, limit: int = 20):
    """扫描所有验证中/失败的账号并自动处理。"""
    rows = pool_store.list_raw()
    targets = []
    for r in rows:
        err = str(r.get("last_error") or "").lower()
        status = str(r.get("status") or "").lower()
        if "checkpoint" in err or status in ("checkpoint", "checkpoint_required"):
            targets.append(r)
    log(f"扫描到 {len(targets)} 个验证中账号")
    results = []
    for r in targets[:limit]:
        results.append(process_account(r, headless=headless))
        time.sleep(2)
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--aid", default="")
    ap.add_argument("--email", default="")
    ap.add_argument("--cookies", default="")
    ap.add_argument("--checkpoint-url", default="")
    ap.add_argument("--scan", action="store_true")
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--limit", type=int, default=20)
    a = ap.parse_args()

    headless = not a.headed

    if a.scan:
        scan_and_process(headless=headless, limit=a.limit)
        return

    if a.cookies and a.checkpoint_url:
        # 直接模式（无号池）
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=headless, args=["--no-sandbox"])
            ctx = browser.new_context(viewport=VIEWPORT, locale="zh-CN")
            set_cookies_to_context(ctx, a.cookies)
            page = ctx.new_page()
            page.goto(a.checkpoint_url, timeout=60000)
            page.wait_for_timeout(4000)
            solve_recaptcha(page, timeout=300)
            upload_face_photo(page, timeout=60)
            wait_checkpoint_done(page, timeout=180)
            print(collect_cookies(ctx))
            browser.close()
        return

    acct = get_account(a.aid, a.email)
    if not acct:
        print(json.dumps({"ok": False, "error": "账号未找到"}, ensure_ascii=False))
        return
    res = process_account(acct, headless=headless)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
