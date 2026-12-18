"""Offline tests for cookie expiration parsing, keepalive, and password/OTP relogin."""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


class CookieRenewalReloginTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        db_file = Path(self._tmp.name) / "test-relogin.db"
        self._prev_env = {
            k: os.environ.get(k)
            for k in (
                "DATABASE_URL",
                "SIGNUP_CLIENT",
                "SIGNUP_AUTO_PASSWORD",
                "PROXY_SCHEDULED_KEEPALIVE",
                "ADMIN_USER",
                "ADMIN_PASSWORD",
                "SIGNUP_CREDENTIALS_KEY",
            )
        }
        os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"
        os.environ["SIGNUP_CLIENT"] = "mock"
        os.environ["SIGNUP_AUTO_PASSWORD"] = "false"
        os.environ["PROXY_SCHEDULED_KEEPALIVE"] = "true"
        os.environ["ADMIN_USER"] = "admin"
        os.environ["ADMIN_PASSWORD"] = "test-admin-pw"
        os.environ["SIGNUP_CREDENTIALS_KEY"] = "test-cred-key"

        from app.config import reload_settings
        from app.db import init_db
        from app.signup import protocol as signup_protocol

        reload_settings()
        init_db()
        signup_protocol._mock_singleton = None

    def tearDown(self) -> None:
        from app.config import reload_settings
        from app.muse_engine import protocol_pool

        for wid in list(protocol_pool._WORKERS.keys()):
            protocol_pool.drop_worker(wid)
        self._tmp.cleanup()
        for k, val in self._prev_env.items():
            if val is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = val
        reload_settings()

    def test_set_cookie_parsing_and_stale_expiry_reset(self) -> None:
        from app.pool import store as pool_store

        updates, deleted, exps = pool_store.parse_set_cookie_headers(
            [
                "hatch_vml=; Max-Age=0; Path=/; HttpOnly",
                "hatch_vml=v1_new; Max-Age=172800; Path=/; Domain=.muse.ai",
                "hatch_gw=; Max-Age=0; Path=/",
                "hatch_sess=sess_abc; Expires=Thu, 31 Dec 2099 23:59:59 GMT; Path=/",
            ],
            now_ts=1_700_000_000,
        )
        self.assertEqual(updates["hatch_vml"], "v1_new")
        self.assertEqual(updates["hatch_sess"], "sess_abc")
        self.assertIn("hatch_gw", deleted)
        self.assertNotIn("hatch_vml", deleted)
        self.assertEqual(exps["hatch_vml"], 1_700_172_800)
        self.assertGreater(exps["hatch_sess"], 1_700_172_800)

        acc = pool_store.add_account(
            cookies={"hatch_sess": "old_s", "hatch_vml": "old_v"},
            cookies_exp={"hatch_vml": 1000},
            email="stale@example.com",
        )
        # Replacing via cookie_header must drop stale expired hatch_vml timestamp.
        updated = pool_store.update(acc["id"], cookie_header="hatch_sess=fresh_s")
        self.assertIsNotNone(updated)
        self.assertIsNone(updated["expires_at"])

    def test_renew_session_http_parses_urllib3_headers_and_unavailable(self) -> None:
        import requests
        from urllib3._collections import HTTPHeaderDict
        from app.muse_engine.engine import MuseEngine

        def make_resp(status: int, payload: dict, set_cookies: list[str]):
            r = requests.Response()
            r.status_code = status
            r._content = __import__("json").dumps(payload).encode()
            raw_headers = HTTPHeaderDict()
            for sc in set_cookies:
                raw_headers.add("Set-Cookie", sc)
            r.raw = SimpleNamespace(headers=raw_headers)
            return r

        r_ok = make_resp(
            200,
            {"status": "assigned", "vm_id": "vm-1", "vm_state": "RUNNING", "endpoint_url": "wss://x"},
            [
                "hatch_vml=; Max-Age=0; Path=/",
                "hatch_vml=fresh_vml_val; Max-Age=172800; Path=/; Domain=.muse.ai",
            ],
        )
        with patch("requests.Session.get", return_value=r_ok):
            res = MuseEngine.renew_session_http({"hatch_sess": "s1"}, {"hatch_vml": 10}, wake_vm=False)
        self.assertTrue(res["assigned"])
        self.assertEqual(res["cookies"]["hatch_vml"], "fresh_vml_val")
        self.assertGreater(res["cookies_exp"]["hatch_vml"], int(time.time()) + 170000)

        r_unavail = make_resp(200, {"status": "unavailable", "vm_resolution_issue": {"kind": "retryable"}}, [])
        with (
            patch("requests.Session.get", return_value=r_unavail),
            patch("time.sleep", return_value=None),
            patch("app.muse_engine.engine.MuseEngine.probe_unavailable_reason", return_value={}),
        ):
            res2 = MuseEngine.renew_session_http({"hatch_sess": "s1"}, {}, wake_vm=False, require_assigned=False)
        self.assertTrue(res2["ok"])
        self.assertFalse(res2["assigned"])
        self.assertEqual(res2["status"], "unavailable")

        from app.muse_engine.engine import MuseCheckpointError

        cp_info = {
            "checkpoint_required": True,
            "checkpoint_url": "https://auth.meta.com/checkpoints/123/",
            "error_type": "checkpointRequired",
            "detail": "Checkpoint required",
        }
        with (
            patch("requests.Session.get", return_value=r_unavail),
            patch("time.sleep", return_value=None),
            patch("app.muse_engine.engine.MuseEngine.probe_unavailable_reason", return_value=cp_info),
        ):
            res3 = MuseEngine.renew_session_http({"hatch_sess": "s1"}, {}, wake_vm=False, require_assigned=False)
            self.assertFalse(res3["ok"])
            self.assertTrue(res3["checkpoint_required"])
            self.assertIn("123", res3["checkpoint_url"])
            with self.assertRaises(MuseCheckpointError):
                MuseEngine.renew_session_http({"hatch_sess": "s1"}, {}, wake_vm=False, require_assigned=True)

    def test_mail_wait_for_code_preserves_rotated_refresh_token_across_polls(self) -> None:
        from app.mail import client as mail_client

        mail_client._ACCESS_CACHE.clear()
        refresh_calls: list[str] = []
        poll_count = 0

        async def fake_refresh(secret: dict) -> tuple[str, str]:
            ref = str(secret.get("refresh_token") or "")
            refresh_calls.append(ref)
            if ref != "rt_1":
                raise mail_client.MailError("stale refresh_token")
            return "acc_tok_1", "rt_2"

        def fake_imap_list(email_addr, secret, access, limit):
            nonlocal poll_count
            poll_count += 1
            if poll_count == 1:
                return []
            return [
                mail_client.MailMessage(
                    id="imap:INBOX:1",
                    subject="用验证码 654321 登录",
                    sender="Meta <notification@email.meta.com>",
                    received_at=time.time(),
                    text="登录码 654321",
                )
            ]

        async def run():
            with (
                patch("app.mail.client.refresh_access_token", side_effect=fake_refresh),
                patch("app.mail.client._imap_list", side_effect=fake_imap_list),
                patch("app.mail.client.asyncio.sleep", return_value=None),
            ):
                return await mail_client.wait_for_code(
                    "u@outlook.com",
                    {"client_id": "cid", "refresh_token": "rt_1"},
                    timeout=15,
                    interval=1,
                )

        code, rotated = asyncio.run(run())
        self.assertEqual(code, "654321")
        self.assertEqual(rotated, "rt_2")
        self.assertEqual(refresh_calls, ["rt_1"])

    def test_relogin_account_via_otp_without_password_and_runtime_401_recovery(self) -> None:
        from app.muse_engine import service
        from app.pool import store as pool_store
        from app.signup import store as signup_store
        from app.signup.import_parse import MailCreds
        from app.signup.protocol import get_muse_client

        email = "otp-relog@outlook.com"
        iid, _ = signup_store.upsert_from_creds(
            MailCreds(email=email, password="mpwd", client_id="cid", refresh_token="rt_old"),
            region="US",
            into_pool=True,
        )
        # Seed MockMuseClient so account already exists & is activated, with NO password.
        mock_client = get_muse_client()
        acct = mock_client._acct(email)
        acct["activated"] = True
        acct["seen"] = True

        acc = pool_store.add_account(
            cookies={"hatch_sess": "expired_sess"},
            label=email,
            email=email,
            signup_item_id=iid,
            assigned=True,
        )
        pool_store.update(acc["id"], ok=False)

        async def fake_fetch_otp(mail_addr, secret, *, lengths=(6, 8), since_ts=0.0):
            # Simulate rotated Microsoft token during OTP fetch
            mock_client.rotated_refresh_token = "rt_rotated"
            msgs = mock_client._mail.get(mail_addr.lower()) or []
            self.assertTrue(msgs)
            import re

            m = re.search(r"\b(\d{6})\b", msgs[0]["text"])
            return m.group(1) if m else None

        with patch.object(mock_client, "fetch_otp_from_mail", side_effect=fake_fetch_otp):
            res = service.relogin_account(acc["id"], force=True, verify_session=True)

        self.assertTrue(res["ok"])
        self.assertTrue(res["relogged"])
        self.assertEqual(res["method"], "otp")
        self.assertEqual(signup_store.get_secret(iid).get("refresh_token"), "rt_rotated")

        refreshed = pool_store.get_public(acc["id"])
        self.assertEqual(refreshed["status"], "ok")
        self.assertTrue(refreshed["ok"])
        self.assertTrue(refreshed["can_relogin"])

        # Now test runtime _renew_if_needed 401 auto-relogin + single-account _sync_chat_stream!
        call_n = 0

        def fake_renew(cookies, expires=None, wake_vm=True, proxy=None, require_assigned=True):
            nonlocal call_n
            call_n += 1
            if cookies.get("hatch_sess") == "expired_sess":
                from app.muse_engine.engine import MuseAuthError

                raise MuseAuthError("HTTP 401")
            return {
                "ok": True,
                "assigned": True,
                "status": "assigned",
                "vm_id": "vm-1",
                "vm_state": "RUNNING",
                "cookies": {**cookies, "hatch_vml": "vml_live"},
                "cookies_exp": {"hatch_vml": int(time.time()) + 172800},
                "session": {"status": "assigned"},
            }

        pool_store.update(acc["id"], cookies={"hatch_sess": "expired_sess"}, ok=True)

        class FakeEng:
            def start(self):
                return None

            def chat_stream(self, cookies, prompt, expires=None, **kw):
                self.last_cookie = cookies.get("hatch_sess")
                yield "hello "
                yield "world"

        fake_eng = FakeEng()
        with (
            patch.object(mock_client, "fetch_otp_from_mail", side_effect=fake_fetch_otp),
            patch("app.muse_engine.engine.MuseEngine.renew_session_http", side_effect=fake_renew),
            patch("app.muse_engine.service.get_engine", return_value=fake_eng),
            patch("app.muse_engine.service.engine_backend", return_value="cdp"),
        ):
            out = "".join(service._sync_chat_stream("hi"))

        self.assertEqual(out, "hello world")
        self.assertNotEqual(fake_eng.last_cookie, "expired_sess")

    def test_relogin_account_via_password_and_inside_running_loop(self) -> None:
        from app.muse_engine import service
        from app.pool import store as pool_store
        from app.signup.protocol import get_muse_client

        email = "pwd-relog@example.com"
        mock_client = get_muse_client()
        acct = mock_client._acct(email)
        acct["activated"] = True
        acct["seen"] = True
        acct["password"] = "StrongPass!123"

        acc = pool_store.add_account(
            cookies={"hatch_sess": "expired_pw"},
            email=email,
            password="StrongPass!123",
            assigned=True,
        )

        # Ensure calling relogin_account from inside an active event loop works safely.
        async def invoke_inside_loop():
            return service.relogin_account(acc["id"], force=True, verify_session=True)

        res = asyncio.run(invoke_inside_loop())
        self.assertTrue(res["ok"])
        self.assertEqual(res["method"], "password")
        new_cookies, _ = pool_store.get_cookies(acc["id"])
        self.assertNotEqual(new_cookies.get("hatch_sess"), "expired_pw")

    def test_jobs_keepalive_expiring_ids_and_actions_and_routes(self) -> None:
        from fastapi.testclient import TestClient
        from app import jobs_keepalive
        from app.main import app
        from app.pool import store as pool_store
        from app.signup import store as signup_store
        from app.signup.import_parse import MailCreds

        # 1) Account with valid ok=True and far expires_at, but stale last_keepalive (>12h) -> included!
        stale_ka = pool_store.add_account(
            cookies={"hatch_sess": "s_stale"},
            cookies_exp={"hatch_vml": int(time.time()) + 48 * 3600},
            email="staleka@example.com",
            password="pw1",
            assigned=True,
        )
        pool_store.update(stale_ka["id"], ok=True)

        # 2) Dead account (ok=False) with relogin credentials -> included when checked_at is missing/old!
        iid, _ = signup_store.upsert_from_creds(
            MailCreds(email="deadrelog@outlook.com", password="p", client_id="c", refresh_token="r"),
            into_pool=True,
        )
        dead_acc = pool_store.add_account(
            cookies={"hatch_sess": "s_dead"},
            email="deadrelog@outlook.com",
            signup_item_id=iid,
            assigned=True,
        )
        pool_store.update(dead_acc["id"], ok=False)

        ids = jobs_keepalive.expiring_ids(12 * 3600, relogin_cooldown_sec=3600)
        self.assertIn(stale_ka["id"], ids)
        self.assertIn(dead_acc["id"], ids)

        # Recent checked_at suppresses immediate retry on dead_acc
        pool_store.update(dead_acc["id"], ok=False, checked=True)
        ids2 = jobs_keepalive.expiring_ids(12 * 3600, relogin_cooldown_sec=3600)
        self.assertNotIn(dead_acc["id"], ids2)

        # Test job start + SQLite persistence for relogin/test actions
        with patch("app.muse_engine.service.relogin_account", return_value={"ok": True, "relogged": True, "method": "password", "assigned": True}):
            async def run_job():
                job = await jobs_keepalive.start_job("relogin", account_ids=[stale_ka["id"]])
                while True:
                    cur = jobs_keepalive.get_job(job["id"])
                    if cur and cur.get("status") in ("done", "error", "stopped"):
                        return cur
                    await asyncio.sleep(0.02)

            done_job = asyncio.run(run_job())
            self.assertEqual(done_job["status"], "done")
            self.assertEqual(done_job["ok"], 1)
            latest = jobs_keepalive.latest_job()
            self.assertIsNotNone(latest)
            self.assertEqual(latest["id"], done_job["id"])

        # Test /api/accounts/{aid}/relogin and /api/accounts/batch relogin
        client = TestClient(app)
        login = client.post("/api/login", json={"user": "admin", "password": "test-admin-pw"})
        self.assertEqual(login.status_code, 200)
        with patch("app.muse_engine.service.relogin_account", return_value={"ok": True, "relogged": True, "method": "otp", "assigned": True, "cookies": {"hatch_sess": "secret"}}):
            r1 = client.post(f"/api/accounts/{dead_acc['id']}/relogin")
            self.assertEqual(r1.status_code, 200)
            body1 = r1.json()
            self.assertTrue(body1["ok"])
            self.assertNotIn("cookies", body1)

            r2 = client.post("/api/accounts/batch", json={"ids": [dead_acc["id"]], "action": "relogin"})
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2.json()["relogged"], 1)

    def test_checkpoint_required_classified_as_invalid_and_excluded_from_schedulers(self) -> None:
        from fastapi.testclient import TestClient
        from app import jobs_keepalive
        from app.main import app
        from app.muse_engine import service
        from app.pool import store as pool_store
        from app.signup import store as signup_store
        from app.signup.import_parse import MailCreds

        iid, _ = signup_store.upsert_from_creds(
            MailCreds(email="cp-acct@outlook.com", password="p", client_id="c", refresh_token="r"),
            into_pool=True,
        )
        acc = pool_store.add_account(
            cookies={"hatch_sess": "cp_sess"},
            email="cp-acct@outlook.com",
            signup_item_id=iid,
            assigned=False,
        )
        renew_cp = {
            "ok": False,
            "assigned": False,
            "status": "unavailable",
            "checkpoint_required": True,
            "checkpoint_url": "https://auth.meta.com/checkpoints/675270400317265/",
            "error": "账号触发 Meta 安全检查点 (checkpointRequired): https://auth.meta.com/checkpoints/675270400317265/",
            "message": "账号触发 Meta 安全检查点 (checkpointRequired): https://auth.meta.com/checkpoints/675270400317265/",
            "cookies": {"hatch_sess": "cp_sess"},
            "cookies_exp": {},
            "refreshed": False,
            "vm_state": None,
        }
        client = TestClient(app)
        login = client.post("/api/login", json={"user": "admin", "password": "test-admin-pw"})
        self.assertEqual(login.status_code, 200)

        with patch("app.muse_engine.service._renew_session_with_proxy_fallback", return_value=(renew_cp, None)):
            res = service.test_account_session(acc["id"])
            self.assertFalse(res["ok"])
            self.assertTrue(res["checkpoint_required"])
            self.assertNotIn("cookies", res)

            r_http = client.post(f"/api/accounts/{acc['id']}/check")
            self.assertEqual(r_http.status_code, 200)
            body = r_http.json()
            self.assertFalse(body["ok"])
            self.assertTrue(body["checkpoint_required"])
            self.assertNotIn("cookies", body)

        pub = pool_store.get_public(acc["id"])
        self.assertEqual(pub["status"], "invalid")
        self.assertFalse(pub["assigned"])
        self.assertTrue(pub["checkpoint_required"])
        self.assertIn("checkpoint", pub["last_error"].lower())

        # Must NOT stay in pending_assign_ids or spam scheduled OTP relogin
        self.assertNotIn(acc["id"], pool_store.pending_assign_ids(cooldown_sec=0))
        self.assertNotIn(acc["id"], jobs_keepalive.expiring_ids(12 * 3600, relogin_cooldown_sec=0))

    def test_provision_vm_browser_tls_accept_tos_recovery_on_unassigned_account(self) -> None:
        from app.muse_engine import service
        from app.pool import store as pool_store
        from app.signup.protocol import MuseProtocolError

        acc = pool_store.add_account(
            cookies={"hatch_sess": "good_sess"},
            email="need-vm@outlook.com",
            assigned=False,
        )
        calls = {"lease": 0, "tos": 0, "renew": 0}

        class FakeHttpClient:
            def __init__(self, *args, **kwargs):
                pass

            async def lease_vm(self, sess, vm_type="standard"):
                calls["lease"] += 1
                if calls["lease"] == 1:
                    raise MuseProtocolError(403, "Forbidden")
                sess.cookies["hatch_vml"] = "leased_vml"
                sess.cookies_exp["hatch_vml"] = int(time.time()) + 172800
                return {"status": "assigned", "vmName": "vm-1", "vmId": "vm-1", "gatewayUrl": "wss://vm-1.local/"}

            async def accept_tos(self, sess):
                calls["tos"] += 1
                return {"ok": True}

        def fake_renew(aid, cookies, expires, *, proxy=None, wake_vm=True, require_assigned=True):
            calls["renew"] += 1
            if calls["renew"] == 1:
                return (
                    {
                        "ok": True,
                        "assigned": False,
                        "status": "none",
                        "checkpoint_required": False,
                        "cookies": dict(cookies),
                        "cookies_exp": dict(expires or {}),
                        "vm_state": None,
                        "refreshed": False,
                    },
                    proxy,
                )
            return (
                {
                    "ok": True,
                    "assigned": True,
                    "status": "assigned",
                    "checkpoint_required": False,
                    "cookies": dict(cookies),
                    "cookies_exp": dict(expires or {}),
                    "vm_state": "RUNNING",
                    "refreshed": False,
                },
                proxy,
            )

        with (
            patch("app.signup.protocol.HttpMuseClient", FakeHttpClient),
            patch("app.muse_engine.engine.MuseEngine.probe_unavailable_reason", return_value={}),
            patch("app.muse_engine.service._renew_session_with_proxy_fallback", side_effect=fake_renew),
        ):
            res = service.test_account_session(acc["id"])

        self.assertTrue(res["ok"])
        self.assertTrue(res["assigned"])
        self.assertEqual(calls["tos"], 1)
        self.assertEqual(calls["lease"], 2)
        pub = pool_store.get_public(acc["id"])
        self.assertEqual(pub["status"], "ok")
        self.assertTrue(pub["assigned"])
        ck, cexp = pool_store.get_cookies(acc["id"])
        self.assertEqual(ck.get("hatch_vml"), "leased_vml")
        self.assertGreater(cexp.get("hatch_vml", 0), int(time.time()))


if __name__ == "__main__":
    unittest.main()
