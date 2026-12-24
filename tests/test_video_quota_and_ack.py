"""Offline regressions for async video ACK waiting and rolling 7d/24h video quota handling."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ATTEMPT_1_REFUSAL = (
    "这支 5 秒反差视频现在也生成不了：视频额度仍在最近 7 天上限状态，提交也会被拦下，我先不重复提交。"
)
ATTEMPT_2_ACK = (
    "这个反差我接住了。已开始生成：16:9 横屏、严格 5 秒、720p，生成好后直接发你。"
)
ATTEMPT_3_ACK = (
    "已开始生成：16:9 横屏、严格 5 秒、720p，做好后发你。"
)
ATTEMPT_4_SOFT_ACK = (
    "这个反差拉满了 😂 已开始生成：严格 16:9 横屏、1280×720、时长 5 秒。"
    "视频额度仍在上限状态，如果这支也被挡住，我会备好素材排进待补队列并告诉你。"
)


class _FakeResponse:
    def __init__(self, status: int = 200, body: bytes = b"{}"):
        self.status = status
        self.body = bytearray(body)

    def json(self):
        import json

        return json.loads(self.body.decode("utf-8"))


class _FakeHatchClient:
    """Minimal Hatch protocol stub emitting queued subscribe events."""

    def __init__(self, events: list[dict], video_bytes: bytes = b"\x00\x00\x00\x18ftypmp42"):
        self.node_id = "node_test_1"
        self.timings: dict[str, float] = {}
        self.responses = {"sub_1": _FakeResponse(200, b"")}
        self._events = list(events)
        self._video_bytes = video_bytes
        self._emitted = False

    def _mark(self, key: str) -> None:
        self.timings[key] = 0.01

    async def connect(self) -> None:
        return None

    async def subscribe(self):
        return "sub_1", {"payload": {"capabilities": []}}

    async def request(self, method: str, path: str, body: dict, timeout: int):
        return _FakeResponse(
            200, b'{"message_id":"ack_user_1","reply_to_message_id":"ack_user_1","session_id":"s1"}'
        )

    async def wait_update(self, sub_id: str, timeout: float) -> None:
        import json

        if not self._emitted and self._events:
            batch = self._events[:1]
            self._events = self._events[1:]
            self.responses[sub_id].body.extend(
                (json.dumps(batch[0], ensure_ascii=False) + "\n").encode("utf-8")
            )
            if not self._events:
                self._emitted = True
            return
        await asyncio.sleep(0.02)

    async def download_bytes(self, resource: dict) -> bytes:
        return self._video_bytes

    async def close(self) -> None:
        return None


class VideoQuotaAndAckTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        db_file = Path(self._tmp.name) / "test-vq.db"
        os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"
        os.environ["MUSE_PROXY_KEY"] = "test-vq-key"

        from app.config import reload_settings
        from app.db import init_db
        from app.muse_engine import service

        service._cfg = None
        service._sticky_id = None
        reload_settings()
        init_db()

    def tearDown(self) -> None:
        from app.config import reload_settings
        from app.muse_engine import service

        service._cfg = None
        service._sticky_id = None
        reload_settings()
        self._tmp.cleanup()

    def test_video_quota_and_ack_classifiers_on_live_messages(self) -> None:
        from app.muse_engine.protocol_engine import (
            has_soft_quota_caveat,
            is_async_media_ack,
            is_video_quota_refusal,
        )
        from app.muse_engine.quota_http import (
            looks_like_quota_exhausted_text,
            looks_like_video_quota_exhausted_text,
        )

        # Video quota matcher catches live rolling 7-day messages without breaking general quota
        self.assertTrue(looks_like_video_quota_exhausted_text(ATTEMPT_1_REFUSAL))
        self.assertTrue(looks_like_video_quota_exhausted_text(ATTEMPT_4_SOFT_ACK))
        self.assertFalse(looks_like_video_quota_exhausted_text(ATTEMPT_2_ACK))
        self.assertFalse(looks_like_video_quota_exhausted_text(ATTEMPT_3_ACK))
        self.assertFalse(looks_like_quota_exhausted_text(ATTEMPT_1_REFUSAL))

        # Refusal vs async ACK vs soft caveat
        self.assertTrue(is_video_quota_refusal(ATTEMPT_1_REFUSAL))
        self.assertFalse(is_video_quota_refusal(ATTEMPT_2_ACK))
        self.assertFalse(is_video_quota_refusal(ATTEMPT_3_ACK))
        self.assertFalse(is_video_quota_refusal(ATTEMPT_4_SOFT_ACK))

        self.assertTrue(is_async_media_ack(ATTEMPT_2_ACK))
        self.assertTrue(is_async_media_ack(ATTEMPT_3_ACK))
        self.assertTrue(is_async_media_ack(ATTEMPT_4_SOFT_ACK))
        self.assertFalse(is_async_media_ack(ATTEMPT_1_REFUSAL))

        self.assertTrue(has_soft_quota_caveat(ATTEMPT_4_SOFT_ACK))
        self.assertFalse(has_soft_quota_caveat(ATTEMPT_2_ACK))

    def test_event_is_ours_accepts_reply_to_ack_message(self) -> None:
        from app.muse_engine.protocol_engine import _event_is_ours

        turn_ids = {"m_ack_1"}
        ours, foreign = _event_is_ours(
            "delta.presentation",
            {
                "message_id": "m_vid_2",
                "reply_to_message_id": "m_ack_1",
                "path": "sandbox://workspace/imagine_media/out.mp4",
            },
            node_id="node_test_1",
            ack_msg_id="ack_user_1",
            turn_msg_ids=turn_ids,
        )
        self.assertTrue(ours)
        self.assertFalse(foreign)
        self.assertIn("m_vid_2", turn_ids)

    def test_protocol_waits_after_async_ack_and_fails_fast_on_refusal(self) -> None:
        from app.muse_engine import protocol_engine
        from app.muse_engine.engine import MuseGenerationError

        engine = protocol_engine.ProtocolEngine.__new__(protocol_engine.ProtocolEngine)
        engine._normalize_image = lambda x: ("", "image/png")

        # 1) Async ACK followed by real video presentation replying to m_ack_1
        ack_then_video = [
            {
                "seq": 1,
                "event": "delta.text_append",
                "payload": {"chat_context": {"device_id": "node_test_1"}, "message_id": "m_ack_1", "text": ATTEMPT_2_ACK},
            },
            {
                "seq": 2,
                "event": "delta.message_done",
                "payload": {"chat_context": {"device_id": "node_test_1"}, "message_id": "m_ack_1", "status": "completed"},
            },
            {
                "seq": 3,
                "event": "delta.presentation",
                "payload": {
                    "message_id": "m_vid_2",
                    "reply_to_message_id": "m_ack_1",
                    "path": "sandbox://workspace/imagine_media/final.mp4",
                    "mime": "video/mp4",
                },
            },
        ]

        async def _run_case(events: list[dict]):
            fake = _FakeHatchClient(events)
            with patch.object(protocol_engine, "HatchProtocolClient", return_value=fake), patch.dict(
                os.environ, {"MUSE_PROTOCOL_POOL": "0"}, clear=False
            ):
                results = []
                async for item in engine._stream(
                    cookies={"hatch_sess": "dummy"},
                    prompt="test video",
                    expect="video",
                    timeout=20,
                    reference_images=None,
                    proxy=None,
                    use_pool=False,
                ):
                    results.append(item)
                return results

        out = asyncio.run(_run_case(ack_then_video))
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["type"], "result")
        self.assertTrue(out[0]["data"].startswith(b"\x00\x00\x00\x18ftyp"))

        # 2) Explicit 7-day video quota refusal fails immediately with quota error
        refusal_events = [
            {
                "seq": 1,
                "event": "delta.text_append",
                "payload": {"chat_context": {"device_id": "node_test_1"}, "message_id": "m_ref_1", "text": ATTEMPT_1_REFUSAL},
            },
            {
                "seq": 2,
                "event": "delta.message_done",
                "payload": {"chat_context": {"device_id": "node_test_1"}, "message_id": "m_ref_1", "status": "completed"},
            },
        ]
        with self.assertRaises(MuseGenerationError) as ctx:
            asyncio.run(_run_case(refusal_events))
        self.assertIn("视频额度已达上限", str(ctx.exception))

    def test_video_cooldown_keeps_chat_alive_and_maps_http_429(self) -> None:
        from fastapi import HTTPException

        from app.muse_engine.engine import MuseGenerationError
        from app.pool import store as pool_store
        from app.routers.v1 import _map_engine_error

        acc = pool_store.add_account(label="acc-video", cookies={"hatch_sess": "x"})
        aid = acc["id"]
        pool_store.update(aid, assigned=1, ok=True)

        until = pool_store.mark_video_cooldown(aid, ATTEMPT_1_REFUSAL, minutes=30)
        self.assertGreater(until, 0)

        # Video channel skips cooled account; chat & image still select it!
        self.assertIsNone(pool_store.pick_account(channel="video"))
        self.assertEqual(pool_store.pick_account(channel="chat")["id"], aid)
        self.assertEqual(pool_store.pick_account(channel="image")["id"], aid)
        self.assertFalse(pool_store.is_quota_exhausted(pool_store.get(aid)["quota_cache"]))
        self.assertIsNotNone(pool_store.earliest_video_cooldown())

        # _map_engine_error returns 429 (not 502) for video quota exhaustion
        with self.assertRaises(HTTPException) as ctx:
            _map_engine_error(MuseGenerationError("视频额度已达上限（7天/24h 滚动限制），请等待恢复或切换账号"))
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertEqual(ctx.exception.detail["error"]["code"], "video_quota_exhausted")

        # Clear restores video selection
        pool_store.clear_video_cooldown(aid)
        self.assertEqual(pool_store.pick_account(channel="video")["id"], aid)

    def test_upstream_v1620_negation_weekly_stale_queue_and_service_anomaly(self) -> None:
        from app.muse_engine import protocol_engine
        from app.muse_engine.engine import MuseGenerationError
        from app.muse_engine.prompts import build_video_prompt, default_video_timeout
        from app.muse_engine.quota_http import (
            is_weekly_video_quota_text,
            looks_like_stale_queue_refusal,
            looks_like_video_quota_exhausted_text,
        )

        # Negations & questions must NOT trigger false quota cooldown
        for benign in (
            "视频额度已经恢复，现在可以正常生成。",
            "视频额度还有剩余，继续为你生成。",
            "Your weekly video limit has not been reached yet.",
            "The video quota has reset and is available.",
            "视频额度已达上限了吗？",
        ):
            self.assertFalse(looks_like_video_quota_exhausted_text(benign), benign)
            self.assertFalse(is_weekly_video_quota_text(benign), benign)

        # Weekly vs 24h rolling classification
        self.assertTrue(is_weekly_video_quota_text(ATTEMPT_1_REFUSAL))
        self.assertTrue(is_weekly_video_quota_text("You've reached your weekly video generation limit."))
        self.assertTrue(looks_like_video_quota_exhausted_text("滚动24小时视频通道额度已用完"))
        self.assertFalse(is_weekly_video_quota_text("滚动24小时视频通道额度已用完"))

        # Stale workspace queue refusal must NOT be treated as async ACK
        stale_msg = "已按待生成队列第 10 组收下，队列现在共 10 组、19 支视频，等你选好顺序或让我重试时再生成。"
        self.assertTrue(looks_like_stale_queue_refusal(stale_msg))
        self.assertTrue(protocol_engine.is_stale_queue_refusal(stale_msg))
        self.assertFalse(protocol_engine.is_async_media_ack(stale_msg))

        # Prompt embeds anti-stale-queue directive
        vprompt = build_video_prompt("一只猫在海边奔跑", duration=15)
        self.assertIn("忽略任何历史待补或待生成队列", vprompt)

        # Tiered video timeout matches upstream v1.6.18
        self.assertEqual(default_video_timeout(5, 360), 420)
        self.assertEqual(default_video_timeout(12, 360), 420)
        self.assertEqual(default_video_timeout(15, 360), 600)
        self.assertEqual(default_video_timeout(20, 360), 600)
        self.assertEqual(default_video_timeout(25, 360), 840)
        self.assertEqual(default_video_timeout(30, 360), 840)

        # Service anomaly & stale queue both fail fast in ProtocolEngine._stream
        engine = protocol_engine.ProtocolEngine.__new__(protocol_engine.ProtocolEngine)
        engine._normalize_image = lambda x: ("", "image/png")

        async def _run_text(text: str):
            events = [
                {
                    "seq": 1,
                    "event": "delta.text_append",
                    "payload": {"chat_context": {"device_id": "node_test_1"}, "message_id": "m_x", "text": text},
                },
                {
                    "seq": 2,
                    "event": "delta.message_done",
                    "payload": {"chat_context": {"device_id": "node_test_1"}, "message_id": "m_x", "status": "completed"},
                },
            ]
            fake = _FakeHatchClient(events)
            with patch.object(protocol_engine, "HatchProtocolClient", return_value=fake), patch.dict(
                os.environ, {"MUSE_PROTOCOL_POOL": "0"}, clear=False
            ):
                out = []
                async for item in engine._stream(
                    cookies={"hatch_sess": "dummy"},
                    prompt="test",
                    expect="video",
                    timeout=15,
                    reference_images=None,
                    proxy=None,
                    use_pool=False,
                ):
                    out.append(item)
                return out

        with self.assertRaises(MuseGenerationError) as ctx_q:
            asyncio.run(_run_text(stale_msg))
        self.assertIn("重置VM", str(ctx_q.exception))

        with self.assertRaises(MuseGenerationError) as ctx_a:
            asyncio.run(_run_text("Message formatting couldn't load"))
        self.assertIn("上游媒体服务暂时异常", str(ctx_a.exception))

    def test_graduated_cooldown_quota_merge_round_robin_and_no_fake_429(self) -> None:
        import time

        from app.muse_engine import service
        from app.muse_engine.engine import MuseGenerationError
        from app.pool import store as pool_store

        a1 = pool_store.add_account(label="acc-1", cookies={"hatch_sess": "c1"})["id"]
        a2 = pool_store.add_account(label="acc-2", cookies={"hatch_sess": "c2"})["id"]
        pool_store.update(a1, assigned=1, ok=True)
        pool_store.update(a2, assigned=1, ok=True)

        # 1) Fair video round-robin: does NOT stick to preferred_id after video success
        p1 = pool_store.pick_account(channel="video")
        self.assertIsNotNone(p1)
        pool_store.record_video_success(p1["id"])
        p2 = pool_store.pick_account(preferred_id=p1["id"], channel="video")
        self.assertIsNotNone(p2)
        self.assertNotEqual(p1["id"], p2["id"])
        self.assertEqual(pool_store.get_public(p1["id"])["video_count_24h"], 1)

        # 2) Graduated weekly cooldown uses resets_at & preserves cooldown across high-usage quota refresh
        now = time.time()
        future_reset = int(now + 10 * 3600)
        pool_store.merge_quota_refresh(
            a2,
            {"found": True, "plan": "Pro", "weekly_used_pct": 93, "resets_at": future_reset},
        )
        until = pool_store.mark_video_cooldown(a2, ATTEMPT_1_REFUSAL)
        self.assertGreaterEqual(until, future_reset)
        self.assertLessEqual(until, int(now + pool_store.VIDEO_WEEKLY_COOLDOWN_MAX_SEC + 10))
        pub2 = pool_store.get_public(a2)
        self.assertTrue(pub2["video_cooling"])
        self.assertEqual(pub2["video_cooldown_mode"], "weekly")

        # Refreshing quota while still at 93% must NOT wipe active video cooldown
        pool_store.merge_quota_refresh(
            a2,
            {"found": True, "plan": "Pro", "weekly_used_pct": 93, "resets_at": future_reset},
        )
        self.assertTrue(pool_store.get_public(a2)["video_cooling"])

        # Refreshing quota when weekly usage resets to 0% MUST auto-clear video cooldown
        pool_store.merge_quota_refresh(
            a2,
            {"found": True, "plan": "Pro", "weekly_used_pct": 0, "resets_at": future_reset + 7 * 86400},
        )
        self.assertFalse(pool_store.get_public(a2)["video_cooling"])

        # 3) No fake 429 loop: a2 is video-cooled, a1 fails with stale-queue (non-quota).
        # run_generation must run ONCE on a1, break cleanly, and surface a1's real error (NOT fake 429).
        pool_store.mark_video_cooldown(a2, ATTEMPT_1_REFUSAL, minutes=60)
        calls: list[str] = []

        class _FakeEng:
            def start(self):
                pass

            def generate(self, cookies, prompt, **kwargs):
                calls.append(str(kwargs.get("account_id")))
                raise MuseGenerationError("该账号历史工作区残留待生成队列，请重置 VM 后重试")

        with patch.object(service, "get_engine", return_value=_FakeEng()), patch.object(
            service, "_renew_if_needed", return_value=({"hatch_sess": "c1"}, {})
        ):
            with self.assertRaises(MuseGenerationError) as ctx:
                service.run_generation("test video", "video", timeout=30)
        self.assertEqual(calls, [a1])
        self.assertIn("重置 VM", str(ctx.exception))

        # 4) When ALL accounts are genuinely video-cooled, run_generation breaks immediately with wait-time 429 error
        pool_store.mark_video_cooldown(a1, ATTEMPT_1_REFUSAL, minutes=45)
        calls.clear()
        with patch.object(service, "get_engine", return_value=_FakeEng()):
            with self.assertRaises(MuseGenerationError) as ctx_all:
                service.run_generation("test video", "video", timeout=30)
        self.assertEqual(calls, [])
        self.assertIn("当前可用账号均已触发视频额度上限", str(ctx_all.exception))

    def test_reset_account_vm_and_admin_endpoints(self) -> None:
        from fastapi.testclient import TestClient

        from app.main import app
        from app.muse_engine import quota_http, service
        from app.pool import store as pool_store

        acc = pool_store.add_account(label="acc-vm", cookies={"hatch_sess": "sess_tok"})
        aid = acc["id"]
        pool_store.update(aid, assigned=1, ok=True)
        pool_store.mark_video_cooldown(aid, ATTEMPT_1_REFUSAL, minutes=60)
        self.assertTrue(pool_store.get_public(aid)["video_cooling"])

        with patch.object(
            quota_http,
            "fetch_live_session_http",
            return_value={
                "status": "assigned",
                "vm_id": "old-vm-11111111",
                "vm_selection": {"revision": 6},
            },
        ), patch.object(
            quota_http,
            "replace_vm_http",
            return_value={
                "ok": True,
                "vmId": "new-vm-22222222",
                "gatewayUrl": "https://new-vm.example.test",
                "vmState": "RUNNING",
            },
        ), patch.object(
            quota_http,
            "sync_vm_selection_best_effort",
            return_value=True,
        ), patch.object(
            service,
            "_renew_session_with_proxy_fallback",
            return_value=(
                {
                    "ok": True,
                    "assigned": True,
                    "cookies": {"hatch_sess": "sess_tok_2"},
                    "cookies_exp": {},
                    "session": {"vm_state": "RUNNING"},
                },
                None,
            ),
        ):
            res = service.reset_account_vm(aid)
        self.assertTrue(res["ok"])
        self.assertEqual(res["old_vm_id"], "old-vm-11111111")
        self.assertEqual(res["vm_id"], "new-vm-22222222")
        self.assertTrue(res["vm_selection_synced"])
        self.assertFalse(pool_store.get_public(aid)["video_cooling"])

        # Admin routes: clear-video-cooldown & reset-vm & batch reset
        pool_store.mark_video_cooldown(aid, ATTEMPT_1_REFUSAL, minutes=60)
        client = TestClient(app)
        with patch("app.routers.accounts.require_admin", return_value="admin"):
            r_clr = client.post(f"/api/accounts/{aid}/clear-video-cooldown")
            self.assertEqual(r_clr.status_code, 200)
            self.assertTrue(r_clr.json()["ok"])
            self.assertFalse(pool_store.get_public(aid)["video_cooling"])

            pool_store.mark_video_cooldown(aid, ATTEMPT_1_REFUSAL, minutes=60)
            with patch.object(service, "test_account_session", return_value={"ok": True}):
                r_batch = client.post("/api/accounts/batch", json={"ids": [aid], "action": "reset"})
            self.assertEqual(r_batch.status_code, 200)
            self.assertFalse(pool_store.get_public(aid)["video_cooling"])

            with patch.object(
                service,
                "reset_account_vm",
                return_value={"ok": True, "id": aid, "vm_id": "vm-99", "message": "ok"},
            ):
                r_vm = client.post(f"/api/accounts/{aid}/reset-vm")
            self.assertEqual(r_vm.status_code, 200)
            self.assertEqual(r_vm.json()["vm_id"], "vm-99")

        # Verify `seconds` alias and duration-aware tiered timeout on /v1/videos
        seen_calls: list[dict] = []

        def fake_queue_video(*, prompt, api_prompt, reference_images, timeout=None, base_url=None, **kwargs):
            seen_calls.append({"api_prompt": api_prompt, "timeout": timeout})
            return {"id": "task_sec_1", "object": "video.task", "status": "queued"}

        with patch.object(service, "queue_video_task", side_effect=fake_queue_video):
            rv = client.post(
                "/v1/videos",
                headers={"Authorization": "Bearer test-vq-key"},
                json={"model": "muse-video-2.0", "prompt": "海浪慢镜头", "seconds": 25},
            )
        self.assertEqual(rv.status_code, 200, rv.text)
        self.assertEqual(len(seen_calls), 1)
        self.assertIn("时长严格为 25 秒", seen_calls[0]["api_prompt"])
        self.assertEqual(seen_calls[0]["timeout"], 840)


if __name__ == "__main__":
    unittest.main()
