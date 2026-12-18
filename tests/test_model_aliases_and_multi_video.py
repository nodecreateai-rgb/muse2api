"""Offline regressions for smart model alias routing, multi-image video, and content endpoints."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


def _mp4(seconds: float = 4.0) -> bytes:
    def box(kind: bytes, body: bytes) -> bytes:
        return (8 + len(body)).to_bytes(4, "big") + kind + body

    mvhd = box(
        b"mvhd",
        b"\0" * 12 + (1000).to_bytes(4, "big") + int(seconds * 1000).to_bytes(4, "big") + b"\0" * 80,
    )
    return (
        box(b"ftyp", b"isom\0\0\2\0isommp41")
        + box(b"moov", mvhd)
        + box(b"mdat", b"x" * 16)
    )


PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aF9sAAAAASUVORK5CYII="
)


class ModelAliasesAndMultiVideoTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        db_file = Path(self._tmp.name) / "test-alias.db"
        media_dir = Path(self._tmp.name) / "media"
        media_dir.mkdir(parents=True, exist_ok=True)
        os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"
        os.environ["MUSE_PROXY_KEY"] = "test-alias-key"
        os.environ["ENGINE_MEDIA_DIR"] = str(media_dir)

        from fastapi.testclient import TestClient

        from app.config import reload_settings
        from app.db import init_db
        from app.main import app
        from app.muse_engine import service

        service._cfg = None
        reload_settings()
        init_db()
        self.media_dir = media_dir
        self._media_patch = patch.object(
            service,
            "media_path",
            side_effect=lambda name: str(self.media_dir / name),
        )
        self._media_patch.start()
        self.client = TestClient(app)
        self.headers = {"Authorization": "Bearer test-alias-key"}

    def tearDown(self) -> None:
        from app.config import reload_settings
        from app.muse_engine import service

        self._media_patch.stop()
        service._cfg = None
        self._tmp.cleanup()
        os.environ.pop("DATABASE_URL", None)
        os.environ.pop("MUSE_PROXY_KEY", None)
        os.environ.pop("ENGINE_MEDIA_DIR", None)
        reload_settings()

    def test_smart_model_aliases_and_models_endpoints_and_key_allowlist(self) -> None:
        from app import api_keys
        from app.muse_engine.model_aliases import resolve_model, resolve_model_known

        for name in (
            "gpt-4o",
            "gpt-4o-2024-11-20",
            "gpt-5",
            "gpt-5-codex",
            "claude-sonnet-4",
            "claude-sonnet-4-20250514",
            "deepseek-chat",
            "deepseek-reasoner",
            "qwen-coder",
            "gemini-2.5-pro",
            "openai/gpt-4o",
            "anthropic/claude-sonnet-4",
        ):
            self.assertEqual(resolve_model(name), "muse-spark", name)

        for name in ("dall-e-3", "gpt-image-1", "flux", "flux-pro", "midjourney", "muse-img"):
            self.assertEqual(resolve_model(name), "muse-image", name)

        for name in ("sora", "sora-2", "veo-3", "kling", "runway", "muse-vid"):
            self.assertEqual(resolve_model(name), "muse-video", name)

        self.assertIsNone(resolve_model_known("no-such-model"))

        for alias, target in (
            ("gpt-4o", "muse-spark"),
            ("gpt-5", "muse-spark"),
            ("claude-sonnet-4", "muse-spark"),
            ("deepseek-chat", "muse-spark"),
            ("dall-e-3", "muse-image"),
            ("sora", "muse-video"),
        ):
            r = self.client.get(f"/v1/models/{alias}", headers=self.headers)
            self.assertEqual(r.status_code, 200, (alias, r.text))
            self.assertEqual(r.json()["alias_for"], target)

        self.assertEqual(
            self.client.get("/v1/models/no-such-model", headers=self.headers).status_code,
            404,
        )
        r_def = self.client.get("/v1/models", headers=self.headers)
        self.assertEqual(r_def.status_code, 200)
        def_ids = {m["id"] for m in r_def.json()["data"]}
        self.assertTrue({"muse-spark", "gpt-4o", "gpt-5", "claude-sonnet-4", "deepseek-chat", "tts-1"}.issubset(def_ids))

        r_all = self.client.get("/v1/models?include_aliases=true", headers=self.headers)
        self.assertEqual(r_all.status_code, 200)
        all_ids = {m["id"] for m in r_all.json()["data"]}
        self.assertTrue({"gpt-4o", "gpt-5", "claude-sonnet-4", "deepseek-chat", "sora"}.issubset(all_ids))

        key_row = api_keys.create_key(name="restricted", models_allow=["muse-spark"])
        api_keys.check_model_allowed(key_row, "gpt-4o")
        api_keys.check_model_allowed(key_row, "claude-sonnet-4")

    def test_chat_completions_alias_and_cross_modal_routing(self) -> None:
        from app.muse_engine import service

        seen_prompts: list[str] = []

        def fake_text(prompt: str, **kwargs):
            seen_prompts.append(prompt)
            yield "ok-from-muse"

        with patch.object(service, "_sync_chat_stream", side_effect=fake_text):
            for model in ("gpt-4o", "gpt-5", "claude-sonnet-4", "deepseek-chat"):
                r = self.client.post(
                    "/v1/chat/completions",
                    headers=self.headers,
                    json={
                        "model": model,
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": f"hi {model}"},
                                    {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
                                ],
                            }
                        ],
                    },
                )
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["choices"][0]["message"]["content"], "ok-from-muse")
        self.assertTrue(all("[图片]" in p for p in seen_prompts))

        # Cross-modal routing for image/video aliases over /v1/chat/completions
        gen_calls: list[tuple[str, str, int]] = []

        def fake_gen(api_prompt: str, expect: str, timeout=None, *, reference_images=None, **kwargs):
            gen_calls.append((api_prompt, expect, len(reference_images or [])))
            fname = "out.mp4" if expect == "video" else "out.png"
            (self.media_dir / fname).write_bytes(b"fake-bytes")
            return {"filename": fname, "size": 10, "kind": expect}, "acc1"

        img1 = "data:image/png;base64," + base64.b64encode(PNG_1X1).decode()
        with patch.object(service, "run_generation", side_effect=fake_gen):
            r_vid = self.client.post(
                "/v1/chat/completions",
                headers=self.headers,
                json={
                    "model": "sora",
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "让[图1]和[图2]联动"},
                                {"type": "image_url", "image_url": {"url": img1}},
                                {"type": "image_url", "image_url": {"url": img1}},
                            ],
                        }
                    ],
                },
            )
            self.assertEqual(r_vid.status_code, 200, r_vid.text)
            body_vid = r_vid.json()
            self.assertEqual(body_vid["resolved_model"], "muse-video")
            self.assertIn("/v1/media/out.mp4", body_vid["choices"][0]["message"]["content"])

        self.assertEqual(len(gen_calls), 1)
        self.assertEqual(gen_calls[0][1], "video")
        self.assertEqual(gen_calls[0][2], 2)

    def test_multi_image_video_json_multipart_and_video_content_endpoint(self) -> None:
        from app.muse_engine import service
        from app.muse_engine import tasks as task_store

        captured: list[dict] = []

        def fake_queue_video(*, prompt, api_prompt, reference_images, timeout=None, base_url=None):
            captured.append(
                {
                    "prompt": prompt,
                    "api_prompt": api_prompt,
                    "refs": list(reference_images),
                }
            )
            t = task_store.create_task("video", prompt)
            return {
                "id": t["id"],
                "task_id": t["id"],
                "object": "video.task",
                "status": "queued",
                "progress": 10,
                "created_at": t["created_at"],
            }

        img1 = "data:image/png;base64," + base64.b64encode(PNG_1X1).decode()
        with patch.object(service, "queue_video_task", side_effect=fake_queue_video):
            # 1) JSON multi-image + alias model
            r1 = self.client.post(
                "/v1/videos",
                headers=self.headers,
                json={
                    "model": "veo-3",
                    "prompt": "[图1] 变成 [图2] 的风格",
                    "images": [img1, {"url": img1}, {"image_url": {"url": img1}}],
                    "aspect_ratio": "9:16",
                    "duration": 8,
                },
            )
            self.assertEqual(r1.status_code, 200, r1.text)

            # 2) JSON first_frame_image + last_frame_image
            r2 = self.client.post(
                "/v1/videos/generations",
                headers=self.headers,
                json={
                    "model": "sora-2",
                    "prompt": "平滑转场",
                    "first_frame_image": img1,
                    "last_frame_image": img1,
                },
            )
            self.assertEqual(r2.status_code, 200, r2.text)

            # 3) multipart/form-data multi-image + audio ref
            r3 = self.client.post(
                "/v1/videos",
                headers=self.headers,
                data={"model": "kling", "prompt": "多图动态视频", "duration": "6", "aspect_ratio": "16:9"},
                files=[
                    ("image", ("f1.png", io.BytesIO(PNG_1X1), "image/png")),
                    ("image[]", ("f2.png", io.BytesIO(PNG_1X1), "image/png")),
                    ("video", ("clip.mp4", io.BytesIO(_mp4(5.0)), "application/octet-stream")),
                ],
            )
            self.assertEqual(r3.status_code, 200, r3.text)

        self.assertEqual(len(captured), 3)
        self.assertEqual(len(captured[0]["refs"]), 3)
        self.assertIn("[图2] / @Image2 是第 2 个附件（图片）", captured[0]["api_prompt"])
        self.assertEqual(len(captured[1]["refs"]), 2)
        self.assertEqual(len(captured[2]["refs"]), 3)

        # Verify GET / HEAD /v1/videos/{id}/content
        vid_bytes = _mp4(5.0)
        (self.media_dir / "vid_ok.mp4").write_bytes(vid_bytes)
        t_ok = task_store.create_task("video", "done")
        task_store.update_task(
            t_ok["id"],
            status="completed",
            url="/v1/media/vid_ok.mp4",
            result={"filename": "vid_ok.mp4", "url": "/v1/media/vid_ok.mp4"},
        )
        rc = self.client.get(f"/v1/videos/{t_ok['id']}/content", headers=self.headers)
        self.assertEqual(rc.status_code, 200)
        self.assertEqual(rc.headers["content-type"], "video/mp4")
        self.assertEqual(rc.content, vid_bytes)
        rh = self.client.head(f"/v1/videos/generations/{t_ok['id']}/content", headers=self.headers)
        self.assertEqual(rh.status_code, 200)

        t_img = task_store.create_task("image", "img")
        task_store.update_task(t_img["id"], status="completed", result={"filename": "vid_ok.mp4"})
        self.assertEqual(
            self.client.get(f"/v1/videos/{t_img['id']}/content", headers=self.headers).status_code,
            404,
        )

    def test_prompts_aspect_ratios_and_protocol_user_media_filtering(self) -> None:
        from app.muse_engine.prompts import build_image_prompt
        from app.muse_engine.protocol_engine import _scoped_media_candidates

        p = build_image_prompt("portrait", aspect_ratio="3:4", kinds=["image"], ref_count=1)
        self.assertIn("3:4 竖向画幅", p)
        self.assertIn("纯净画面要求", p)

        # Ensure _scoped_media_candidates never pulls user-turn images back as generated output
        output: list = []
        payload = {
            "chat_context": {"device_id": "n1"},
            "message_id": "m_done",
            "transcript": {
                "reply_to_message_id": "ack_1",
                "messages": [
                    {
                        "id": "m_user",
                        "role": "user",
                        "chat_context": {"device_id": "n1"},
                        "content": [{"path": "sandbox://workspace/custom/upload.png", "mime": "image/png"}],
                    },
                    {
                        "id": "m_done",
                        "role": "assistant",
                        "chat_context": {"device_id": "n1"},
                        "content": [{"path": "sandbox://workspace/imagine_media/gen.mp4", "mime": "video/mp4"}],
                    },
                ],
            },
        }
        _scoped_media_candidates("delta.message_done", payload, node_id="n1", marker=None, output=output)
        paths = [c["resource"]["path"] for c in output]
        self.assertEqual(paths, ["sandbox://workspace/imagine_media/gen.mp4"])

    def test_static_ui_allows_10_refs_on_video(self) -> None:
        js_text = Path("/root/domiex/muse2api/static/app.js").read_text(encoding="utf-8")
        self.assertIn("id: 'muse-video', name: 'Muse Video', label: 'Muse Video', group: 'video', refImages: 10", js_text)
        self.assertIn("group = 'video'; refImages = 10", js_text)


if __name__ == "__main__":
    unittest.main()
