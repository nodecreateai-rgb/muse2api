#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
muse.ai checkpoint 适配层
=========================
reCAPTCHA 求解 **完全复用** /root/captcha_solver.py 的成熟实现（已移植 + Meta 适配），
本文件只负责：过脸上传、完成检测、cookie 收集。

移植版模块: app/muse_captcha.py  (源自 colab 登录时代验证过能过 reCAPTCHA 的原版)
"""
from __future__ import annotations

import logging
import time
from pathlib import Path

from app import muse_captcha
from app.muse_captcha import log, ask_vision  # noqa: F401

logger = logging.getLogger("muse.checkpoint")

REAL_FACE_IMAGE = "/root/domiex/muse2api/真人.png"


def solve_recaptcha(page, timeout: int = 2400) -> bool:
    """
    【直接调用移植版成熟求解器】——状态机 + 并发逐格 + 递减型 + 错误重试
    返回 True = reCAPTCHA 已通过（或进入过脸阶段）。
    """
    log("调用移植版 reCAPTCHA 求解器 (原 colab captcha_solver)")
    try:
        return bool(muse_captcha.solve(page, timeout=timeout))
    except Exception as e:
        log(f"求解器异常: {str(e)[:150]}")
        return False


def upload_face_photo(page, timeout: int = 90) -> bool:
    """上传真人.png 完成过脸。"""
    if not Path(REAL_FACE_IMAGE).exists():
        log(f"过脸图片不存在: {REAL_FACE_IMAGE}")
        return False

    deadline = time.time() + timeout
    tried_click = False

    while time.time() < deadline:
        # 1) 直接找 file input（最可靠）
        try:
            inputs = page.query_selector_all('input[type="file"]')
            for inp in inputs:
                try:
                    inp.set_input_files(REAL_FACE_IMAGE)
                    log(f"已上传过脸图片: {REAL_FACE_IMAGE}")
                    page.wait_for_timeout(4000)
                    return True
                except Exception as e:
                    log(f"set_input_files 失败: {str(e)[:60]}")
        except Exception:
            pass

        # 2) 也检查 iframe 内的 input
        for f in page.frames:
            try:
                inputs = f.query_selector_all('input[type="file"]')
                for inp in inputs:
                    try:
                        inp.set_input_files(REAL_FACE_IMAGE)
                        log(f"已上传过脸图片(iframe): {REAL_FACE_IMAGE}")
                        page.wait_for_timeout(4000)
                        return True
                    except Exception:
                        pass
            except Exception:
                pass

        # 3) 点"上传照片"按钮触发 file chooser
        if not tried_click:
            tried_click = True
            for kw in ("上传照片", "上传", "选择照片", "Upload", "Add photo"):
                try:
                    btn = page.locator(f'button:has-text("{kw}"), div[role=button]:has-text("{kw}")')
                    if btn.count() >= 1:
                        with page.expect_file_chooser(timeout=5000) as fc_info:
                            btn.first.click(timeout=3000)
                        fc = fc_info.value
                        fc.set_files(REAL_FACE_IMAGE)
                        log(f"通过 file chooser 上传: {kw}")
                        page.wait_for_timeout(4000)
                        return True
                except Exception:
                    continue

        page.wait_for_timeout(2000)

    log("过脸上传未找到入口")
    return False


def wait_checkpoint_done(page, timeout: int = 240) -> bool:
    """
    轮询直到 checkpoint 完成。
    判据（来自 HAR）：离开 checkpoints 页 / 出现完成文案 / state_hash=completed
    """
    deadline = time.time() + timeout
    last_log = 0
    while time.time() < deadline:
        try:
            url = page.url or ""
            body = page.locator("body").inner_text(timeout=2500) or ""

            # 离开 checkpoint 页 = 通过
            if "checkpoints/" not in url:
                log(f"已离开 checkpoint 页 -> 完成: {url[:80]}")
                return True

            # 完成文案
            for kw in ("已完成", "验证成功", "验证已完成", "Completed", "You're all set",
                       "审核通过", "已通过"):
                if kw in body:
                    log(f"页面显示验证完成 ({kw})")
                    return True

            # 有"继续"且无验证控件 = 可能需要点继续回跳
            if "继续" in body and "请验证你是真人" not in body:
                try:
                    btn = page.locator('button:has-text("继续"), div[role=button]:has-text("继续")')
                    if btn.count() >= 1:
                        btn.first.click(timeout=3000)
                        log("点击‘继续’完成回跳")
                        page.wait_for_timeout(3000)
                        continue
                except Exception:
                    pass

            now = int(time.time())
            if now - last_log >= 20:
                last_log = now
                log(f"等待 checkpoint 完成... url={url[:60]} body={body[:60]!r}")
        except Exception:
            pass
        page.wait_for_timeout(2500)

    log("checkpoint 等待超时")
    return False


def collect_cookies(context) -> str:
    """收集浏览器上下文的所有 cookie。"""
    parts = []
    try:
        for c in context.cookies():
            parts.append(f"{c['name']}={c['value']}")
    except Exception as e:
        log(f"收集 cookie 失败: {str(e)[:60]}")
    return "; ".join(parts)
