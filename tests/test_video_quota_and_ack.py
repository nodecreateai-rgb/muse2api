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


if __name__ == "__main__":
    unittest.main()
